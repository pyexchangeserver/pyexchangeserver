"""Authenticated submission (MSA, RFC 6409): the SMTP AUTH surface standard mail
clients send through. Two listener roles — STARTTLS submission (587) and
implicit TLS (465) — over the shared argon2 store and the durable submit()
pipeline. Servers bind on ephemeral ports (0); the client is aiosmtplib over a
private trustme CA."""

from __future__ import annotations

import asyncio
import ssl
from collections.abc import AsyncIterator
from dataclasses import dataclass
from email.message import EmailMessage
from pathlib import Path

import aiosmtplib
import pytest
import pytest_asyncio
import trustme
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.__main__ import _inbound_smtp_factory
from pyexchangeserver.config import Config
from pyexchangeserver.content.mime import parse_message
from pyexchangeserver.smtp import inbound as inbound_module
from pyexchangeserver.smtp.auth import SmtpAuthenticator
from pyexchangeserver.smtp.inbound import InboundHandler
from pyexchangeserver.smtp.msa import (
    MsaHandler,
    implicit_tls_smtp_factory,
    submission_smtp_factory,
)
from pyexchangeserver.store import (
    Folder,
    Item,
    Mailbox,
    OutboundMessage,
    OutboundState,
    SpecialFolder,
    User,
    UserAddress,
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)


@dataclass(frozen=True)
class Msa:
    factory: sessionmaker[Session]
    submission_port: int  # STARTTLS (587 role)
    smtps_port: int  # implicit TLS (465 role)
    client_ctx: ssl.SSLContext


@pytest_asyncio.fixture
async def msa(tmp_path: Path) -> AsyncIterator[Msa]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'msa.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        alice = create_user(session, "alice@example.com", "pw")
        session.add(UserAddress(user_id=alice.id, address="ali@example.com"))
        create_user(session, "bob@example.com", "pw")

    ca = trustme.CA()
    server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ca.issue_cert("localhost", "127.0.0.1").configure_cert(server_ctx)
    client_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ca.configure_trust(client_ctx)

    handler = MsaHandler(factory)
    loop = asyncio.get_running_loop()
    submission = await loop.create_server(
        submission_smtp_factory(handler, server_ctx), host="127.0.0.1", port=0
    )
    smtps = await loop.create_server(
        implicit_tls_smtp_factory(handler), host="127.0.0.1", port=0, ssl=server_ctx
    )
    try:
        yield Msa(
            factory=factory,
            submission_port=submission.sockets[0].getsockname()[1],
            smtps_port=smtps.sockets[0].getsockname()[1],
            client_ctx=client_ctx,
        )
    finally:
        submission.close()
        smtps.close()
        await submission.wait_closed()
        await smtps.wait_closed()


def _client(msa: Msa, *, implicit: bool) -> aiosmtplib.SMTP:
    """A connected-on-enter aiosmtplib client for one listener role."""
    if implicit:
        return aiosmtplib.SMTP(
            hostname="127.0.0.1", port=msa.smtps_port, use_tls=True, tls_context=msa.client_ctx
        )
    return aiosmtplib.SMTP(
        hostname="127.0.0.1", port=msa.submission_port, start_tls=True, tls_context=msa.client_ctx
    )


def _message(
    *, from_: str, to: str = "carol@remote.example", subject: str = "Hi", body: str = "hello"
) -> bytes:
    msg = EmailMessage()
    msg["From"] = from_
    msg["To"] = to
    msg["Subject"] = subject
    msg.set_content(body)
    return msg.as_bytes()


@dataclass(frozen=True)
class OutboundSnapshot:
    envelope_from: str
    state: OutboundState
    mime_blob: bytes


def _outbound(msa: Msa) -> list[OutboundSnapshot]:
    with session_scope(msa.factory) as session:
        return [
            OutboundSnapshot(row.envelope_from, row.state, row.mime_blob)
            for row in session.scalars(select(OutboundMessage))
        ]


def _inbox_subjects(msa: Msa, address: str) -> list[str]:
    with session_scope(msa.factory) as session:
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
        items = session.scalars(select(Item).where(Item.folder_id == inbox.id)).all()
        return [item.subject or "" for item in items]


def _sent_item_count(msa: Msa, address: str) -> int:
    with session_scope(msa.factory) as session:
        mailbox = session.scalar(
            select(Mailbox).join(Mailbox.owner).where(User.primary_address == address)
        )
        assert mailbox is not None
        sent = session.scalar(
            select(Folder).where(
                Folder.mailbox_id == mailbox.id,
                Folder.special_role == SpecialFolder.SENT.value,
            )
        )
        assert sent is not None
        return len(session.scalars(select(Item).where(Item.folder_id == sent.id)).all())


async def test_auth_plain_over_starttls_submits(msa: Msa) -> None:
    """AUTH PLAIN succeeds over the STARTTLS-upgraded submission port, and the
    authenticated send lands in the shared outbound queue."""
    async with _client(msa, implicit=False) as client:
        await client.ehlo()
        response = await client.auth_plain("alice@example.com", "pw")
        assert response.code == 235  # RFC 4954: authentication succeeded
        await client.sendmail(
            "alice@example.com", ["carol@remote.example"], _message(from_="alice@example.com")
        )
    queued = _outbound(msa)
    assert len(queued) == 1
    assert queued[0].envelope_from == "alice@example.com"
    assert queued[0].state == OutboundState.QUEUED


async def test_auth_login_over_implicit_tls_submits(msa: Msa) -> None:
    """AUTH LOGIN succeeds on the implicit-TLS (465-role) socket — the SMTP() is
    built without a tls_context and auth_require_tls=False, so AUTH is advertised
    on the already-encrypted socket rather than drawing 538."""
    async with _client(msa, implicit=True) as client:
        await client.ehlo()
        response = await client.auth_login("alice@example.com", "pw")
        assert response.code == 235
        await client.sendmail(
            "alice@example.com", ["carol@remote.example"], _message(from_="alice@example.com")
        )
    assert len(_outbound(msa)) == 1


async def test_bad_password_rejected(msa: Msa) -> None:
    async with _client(msa, implicit=False) as client:
        await client.ehlo()
        with pytest.raises(aiosmtplib.SMTPAuthenticationError):
            await client.auth_plain("alice@example.com", "wrong")
    assert _outbound(msa) == []


async def test_unauthenticated_mail_from_refused_530_on_starttls(msa: Msa) -> None:
    """auth_required=True: an unauthenticated MAIL FROM is refused 530 before the
    transaction is accepted — proof the submission port is not an open relay."""
    async with _client(msa, implicit=False) as client:
        await client.ehlo()
        with pytest.raises(aiosmtplib.SMTPSenderRefused) as exc:
            await client.mail("alice@example.com")
        assert exc.value.code == 530
    assert _outbound(msa) == []


async def test_unauthenticated_mail_from_refused_530_on_implicit_tls(msa: Msa) -> None:
    """The same 530 open-relay refusal holds on the implicit-TLS port."""
    async with _client(msa, implicit=True) as client:
        await client.ehlo()
        with pytest.raises(aiosmtplib.SMTPSenderRefused) as exc:
            await client.mail("alice@example.com")
        assert exc.value.code == 530
    assert _outbound(msa) == []


async def test_mail_from_not_authenticated_user_refused_553(msa: Msa) -> None:
    """The envelope MAIL FROM must resolve to the authenticated user; another
    (real, local) mailbox's address is refused 553 5.7.1 — canonicalized through
    user_by_address, never raw string equality."""
    async with _client(msa, implicit=False) as client:
        await client.ehlo()
        await client.auth_plain("alice@example.com", "pw")
        with pytest.raises(aiosmtplib.SMTPSenderRefused) as exc:
            await client.mail("bob@example.com")
        assert exc.value.code == 553
    assert _outbound(msa) == []


async def test_mail_from_alias_accepted(msa: Msa) -> None:
    """An alias of the authenticated user is an owned reverse-path: MAIL FROM the
    alias is accepted (250), matched through user_by_address, and submits."""
    async with _client(msa, implicit=False) as client:
        await client.ehlo()
        await client.auth_plain("alice@example.com", "pw")
        response = await client.mail("ali@example.com")
        assert response.code == 250
        await client.rcpt("carol@remote.example")
        await client.data(_message(from_="ali@example.com", subject="Alias"))
    queued = _outbound(msa)
    assert len(queued) == 1
    assert b"Subject: Alias" in queued[0].mime_blob


async def test_forged_header_from_rewritten_to_authenticated_user(msa: Msa) -> None:
    """The header From runs the same enforce_send_identity gate as EAS: a From
    the authenticated user neither owns nor may send on behalf of is rewritten to
    their primary address, so an authed client can't emit mail as anyone else."""
    async with _client(msa, implicit=False) as client:
        await client.ehlo()
        await client.auth_plain("alice@example.com", "pw")
        await client.sendmail(
            "alice@example.com",
            ["carol@remote.example"],
            _message(from_="CEO <ceo@other.example>", subject="Forged"),
        )
    (queued,) = _outbound(msa)
    parsed = parse_message(queued.mime_blob)
    assert parsed.sender is not None
    assert parsed.sender.address == "alice@example.com"


async def test_envelope_rcpt_absent_from_headers_is_delivered_bcc_case(msa: Msa) -> None:
    """RCPT TO is authoritative: a recipient present only in the SMTP envelope —
    never in any To/Cc/Bcc header — is still delivered. MUAs put Bcc recipients
    only in RCPT TO, so the header-derived path would silently drop them."""
    async with _client(msa, implicit=False) as client:
        await client.ehlo()
        await client.auth_plain("alice@example.com", "pw")
        # Header To names only carol (remote); bob (local) rides the envelope alone.
        await client.sendmail(
            "alice@example.com",
            ["carol@remote.example", "bob@example.com"],
            _message(from_="alice@example.com", to="carol@remote.example", subject="Quiet"),
        )
    # bob was delivered even though he appears in no header.
    assert _inbox_subjects(msa, "bob@example.com") == ["Quiet"]
    # carol (remote, header + envelope) is queued for relay; the Bcc header, had
    # there been one, never reaches the wire.
    (queued,) = _outbound(msa)
    assert queued.state == OutboundState.QUEUED
    assert b"Bcc" not in queued.mime_blob


async def test_no_server_side_sent_copy(msa: Msa) -> None:
    """submit(save_to_sent=False): the MSA never writes a server-side Sent copy —
    a standard mail client files its own, so the field-pass sees exactly one, not two."""
    async with _client(msa, implicit=False) as client:
        await client.ehlo()
        await client.auth_plain("alice@example.com", "pw")
        await client.sendmail(
            "alice@example.com", ["carol@remote.example"], _message(from_="alice@example.com")
        )
    assert _sent_item_count(msa, "alice@example.com") == 0


# --------------------------------------------------------------------------- #
# Port 25 (the MX listener) with OPTIONAL authenticated submission: devices
# hardcoded to port 25 (scan-to-email printers) do STARTTLS + AUTH there. The
# listener is built by the real `_inbound_smtp_factory`; authentication is
# optional, so unauthenticated sessions must stay plain MX.
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Mx:
    factory: sessionmaker[Session]
    port: int
    client_ctx: ssl.SSLContext


@pytest_asyncio.fixture
async def mx(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Mx]:
    # Hostile-looking inbound verdicts (SPF fail, no DKIM, DMARC p=reject) so a
    # message that WAS run through the inbound-auth pipeline is identifiable:
    # stamped and filed to Junk.
    monkeypatch.setattr(
        inbound_module, "_default_spf_resolver", lambda i, s, h: ("fail", "not authorized")
    )
    monkeypatch.setattr(inbound_module, "_default_dkim_dnsfunc", lambda name, timeout=5: None)
    monkeypatch.setattr(
        inbound_module,
        "_default_dmarc_resolver",
        lambda name: "v=DMARC1; p=reject; adkim=r; aspf=r",
    )
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'mx.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        alice = create_user(session, "alice@example.com", "pw")
        session.add(UserAddress(user_id=alice.id, address="ali@example.com"))
        create_user(session, "bob@example.com", "pw")

    ca = trustme.CA()
    server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ca.issue_cert("localhost", "127.0.0.1").configure_cert(server_ctx)
    client_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ca.configure_trust(client_ctx)

    config = Config(inbound_auth_enabled=True, authserv_id="mx.example.com")
    handler = InboundHandler(factory, config=config)
    server = await asyncio.get_running_loop().create_server(
        _inbound_smtp_factory(handler, server_ctx, SmtpAuthenticator(factory)),
        host="127.0.0.1",
        port=0,
    )
    try:
        yield Mx(factory, server.sockets[0].getsockname()[1], client_ctx)
    finally:
        server.close()
        await server.wait_closed()


def _mx_client(mx: Mx, *, starttls: bool) -> aiosmtplib.SMTP:
    return aiosmtplib.SMTP(
        hostname="127.0.0.1", port=mx.port, start_tls=starttls, tls_context=mx.client_ctx
    )


def _mx_outbound(mx: Mx) -> list[OutboundSnapshot]:
    with session_scope(mx.factory) as session:
        return [
            OutboundSnapshot(row.envelope_from, row.state, row.mime_blob)
            for row in session.scalars(select(OutboundMessage))
        ]


def _mx_folder_subjects(mx: Mx, address: str, role: SpecialFolder) -> list[str]:
    with session_scope(mx.factory) as session:
        mailbox = session.scalar(
            select(Mailbox).join(Mailbox.owner).where(User.primary_address == address)
        )
        assert mailbox is not None
        folder = session.scalar(
            select(Folder).where(Folder.mailbox_id == mailbox.id, Folder.special_role == role.value)
        )
        assert folder is not None
        return [
            i.subject or ""
            for i in session.scalars(select(Item).where(Item.folder_id == folder.id))
        ]


async def test_port25_auth_refused_538_before_starttls(mx: Mx) -> None:
    """auth_require_tls stays True: credentials are never accepted in clear."""
    async with _mx_client(mx, starttls=False) as client:
        await client.ehlo()
        assert not client.supports_extension("auth")
        response = await client.execute_command(b"AUTH", b"PLAIN")
        assert response.code == 538


@pytest.mark.parametrize("mechanism", ["plain", "login"])
async def test_port25_auth_succeeds_after_starttls(mx: Mx, mechanism: str) -> None:
    """The printer scenario: STARTTLS then AUTH on port 25 with valid credentials
    is accepted (235). Before the authenticator was wired this drew 535."""
    async with _mx_client(mx, starttls=True) as client:
        await client.ehlo()
        auth = client.auth_plain if mechanism == "plain" else client.auth_login
        response = await auth("alice@example.com", "pw")
        assert response.code == 235


async def test_port25_wrong_credentials_rejected(mx: Mx) -> None:
    async with _mx_client(mx, starttls=True) as client:
        await client.ehlo()
        with pytest.raises(aiosmtplib.SMTPAuthenticationError):
            await client.auth_plain("alice@example.com", "wrong")
    assert _mx_outbound(mx) == []


async def test_port25_authenticated_relays_external_recipient(mx: Mx) -> None:
    """Authenticated: any recipient is accepted and the message is queued via the
    submission path (no Sent copy), exactly like the MSA."""
    async with _mx_client(mx, starttls=True) as client:
        await client.ehlo()
        await client.auth_login("alice@example.com", "pw")
        await client.sendmail(
            "alice@example.com", ["carol@remote.example"], _message(from_="alice@example.com")
        )
    (queued,) = _mx_outbound(mx)
    assert queued.envelope_from == "alice@example.com"
    assert queued.state == OutboundState.QUEUED
    assert _mx_folder_subjects(mx, "alice@example.com", SpecialFolder.SENT) == []


async def test_port25_authenticated_submission_not_stamped_as_inbound(mx: Mx) -> None:
    """Our own user's submission must not be judged as foreign inbound mail: no
    Authentication-Results / Received stamp, even though the (patched) verdicts
    would have failed it."""
    async with _mx_client(mx, starttls=True) as client:
        await client.ehlo()
        await client.auth_plain("alice@example.com", "pw")
        await client.sendmail(
            "alice@example.com",
            ["bob@example.com", "carol@remote.example"],
            _message(from_="alice@example.com", subject="Mine"),
        )
    (queued,) = _mx_outbound(mx)
    assert b"Authentication-Results" not in queued.mime_blob
    # Local recipient delivered by submit() straight to Inbox, not filed to Junk.
    assert _mx_folder_subjects(mx, "bob@example.com", SpecialFolder.JUNK) == []


async def test_port25_authenticated_foreign_sender_refused_553(mx: Mx) -> None:
    async with _mx_client(mx, starttls=True) as client:
        await client.ehlo()
        await client.auth_plain("alice@example.com", "pw")
        with pytest.raises(aiosmtplib.SMTPSenderRefused) as exc:
            await client.mail("bob@example.com")
        assert exc.value.code == 553
        # An alias the user owns is fine.
        assert (await client.mail("ali@example.com")).code == 250
    assert _mx_outbound(mx) == []


async def test_port25_authenticated_alias_sender_accepted(mx: Mx) -> None:
    async with _mx_client(mx, starttls=True) as client:
        await client.ehlo()
        await client.auth_plain("alice@example.com", "pw")
        await client.sendmail(
            "ali@example.com", ["carol@remote.example"], _message(from_="ali@example.com")
        )
    assert len(_mx_outbound(mx)) == 1


@pytest.mark.parametrize("starttls", [False, True])
async def test_port25_unauthenticated_cannot_relay(mx: Mx, starttls: bool) -> None:
    """No open relay: without AUTH an external recipient is 550, with or without
    TLS, and nothing is queued."""
    async with _mx_client(mx, starttls=starttls) as client:
        await client.ehlo()
        await client.mail("anyone@remote.example")
        with pytest.raises(aiosmtplib.SMTPRecipientRefused) as exc:
            await client.rcpt("carol@remote.example")
        assert exc.value.code == 550
    assert _mx_outbound(mx) == []


async def test_port25_failed_auth_does_not_unlock_relay(mx: Mx) -> None:
    """A rejected AUTH leaves the session unauthenticated: still MX-only."""
    async with _mx_client(mx, starttls=True) as client:
        await client.ehlo()
        with pytest.raises(aiosmtplib.SMTPAuthenticationError):
            await client.auth_plain("alice@example.com", "wrong")
        await client.mail("anyone@remote.example")
        with pytest.raises(aiosmtplib.SMTPRecipientRefused) as exc:
            await client.rcpt("carol@remote.example")
        assert exc.value.code == 550


#: ``AUTH=`` of MAIL FROM as other servers write it: nobody known, a mailbox (``+3D`` is ``=``).
AUTH_PARAMETERS = ["AUTH=<>", "auth=<>", "AUTH=e+3Dmc2@remote.example", "AUTH=alice@example.com"]


@pytest.mark.parametrize("parameter", AUTH_PARAMETERS)
async def test_port25_takes_the_auth_parameter_of_another_mail_server(
    mx: Mx, parameter: str
) -> None:
    """A server that offers AUTH must take AUTH= on MAIL FROM from anybody (RFC 4954 section 5);
    Microsoft's servers write AUTH=<> to one that does. It was refused with 555, for good."""
    async with _mx_client(mx, starttls=True) as client:
        await client.ehlo()
        assert client.supports_extension("auth")
        await client.sendmail(
            "carol@remote.example",
            ["bob@example.com"],
            _message(from_="carol@remote.example", to="bob@example.com", subject="Hello Bob"),
            mail_options=[parameter],
        )
    # (Junk is where this server's checks file a message from outside)
    assert _mx_folder_subjects(mx, "bob@example.com", SpecialFolder.JUNK) == ["Hello Bob"]


@pytest.mark.parametrize("parameter", AUTH_PARAMETERS)
async def test_port25_the_auth_parameter_signs_nobody_in(mx: Mx, parameter: str) -> None:
    async with _mx_client(mx, starttls=True) as client:
        await client.ehlo()
        assert (await client.mail("alice@example.com", options=[parameter])).code == 250
        with pytest.raises(aiosmtplib.SMTPRecipientRefused) as exc:
            await client.rcpt("carol@remote.example")
        assert exc.value.code == 550
    assert _mx_outbound(mx) == []


@pytest.mark.parametrize("implicit", [False, True])
@pytest.mark.parametrize("parameter", ["AUTH=<>", "AUTH=bob@example.com"])
async def test_submission_takes_the_auth_parameter_and_does_not_go_by_it(
    msa: Msa, parameter: str, implicit: bool
) -> None:
    """A mail server that hands its mail in through an account may name the writer."""
    async with _client(msa, implicit=implicit) as client:
        await client.login("alice@example.com", "pw")
        message = _message(from_="alice@example.com")
        await client.sendmail(
            "alice@example.com", ["carol@remote.example"], message, mail_options=[parameter]
        )
    (queued,) = _outbound(msa)
    assert queued.envelope_from == "alice@example.com" and b"bob@" not in queued.mime_blob


async def test_port25_an_unknown_parameter_is_refused_and_logged_once(
    mx: Mx, caplog: pytest.LogCaptureFixture
) -> None:
    async with _mx_client(mx, starttls=True) as client:
        await client.ehlo()
        with caplog.at_level("INFO", logger="pyexchangeserver.smtp.datastage"):
            for options in (["SIZE=9", "FOO=1"], ["AUTH"], ["FOO=2"]):
                with pytest.raises(aiosmtplib.SMTPSenderRefused) as mail:
                    await client.mail("carol@remote.example", options=options)
                assert mail.value.code == 555
            await client.mail("carol@remote.example")
            for option in ("NOTIFY=NEVER", "AUTH=<>"):
                with pytest.raises(aiosmtplib.SMTPRecipientRefused) as rcpt:
                    await client.rcpt("bob@example.com", options=[option])
                assert rcpt.value.code == 555
    (line,) = [record.getMessage() for record in caplog.records]
    assert line.endswith("MAIL FROM refused: unknown parameter FOO") and "carol" not in line


async def test_port25_unauthenticated_inbound_still_runs_auth_pipeline(mx: Mx) -> None:
    """MX regression fence: an unauthenticated message to a local recipient goes
    through authenticate_inbound — stamped, and (SPF fail + DMARC reject)
    dispositioned to Junk — and is not queued for relay."""
    async with _mx_client(mx, starttls=False) as client:
        await client.ehlo()
        await client.sendmail(
            "spoof@remote.example",
            ["bob@example.com"],
            _message(from_="spoof@remote.example", to="bob@example.com", subject="Inbound"),
        )
    assert _mx_folder_subjects(mx, "bob@example.com", SpecialFolder.JUNK) == ["Inbound"]
    assert _mx_folder_subjects(mx, "bob@example.com", SpecialFolder.INBOX) == []
    with session_scope(mx.factory) as session:
        junk_blobs = [
            i.mime_blob or b""
            for i in session.scalars(select(Item).where(Item.subject == "Inbound"))
        ]
    assert b"mx.example.com;" in junk_blobs[0]
    assert b"dmarc=fail" in junk_blobs[0]
    assert _mx_outbound(mx) == []


# --- 465 log noise ----------------------------------------------------------------------


def _insecure_ctx() -> ssl.SSLContext:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


def test_implicit_tls_factory_builds_without_the_auth_tls_warning(
    msa: Msa, caplog: pytest.LogCaptureFixture
) -> None:
    """The 465 factory keeps auth_require_tls=True now, so aiosmtpd's 'Requiring AUTH while not
    requiring TLS' UserWarning and its log line are never produced."""
    import warnings

    handler = MsaHandler(msa.factory)
    with warnings.catch_warnings(), caplog.at_level("WARNING"):
        warnings.simplefilter("error")
        server = implicit_tls_smtp_factory(handler)()
    assert server._auth_require_tls is True  # noqa: SLF001
    assert not [r for r in caplog.records if "auth_require_tls" in r.getMessage()]


async def test_implicit_tls_advertises_auth_and_accepts_it(msa: Msa) -> None:
    async with _client(msa, implicit=True) as client:
        await client.ehlo()
        assert client.supports_extension("auth")
        assert (await client.auth_plain("alice@example.com", "pw")).code == 235


async def test_implicit_tls_session_over_cleartext_transport_refuses_auth(msa: Msa) -> None:
    """The marker is only set for a transport that reports TLS: bound WITHOUT ssl= (a
    misconfiguration), AUTH is not advertised and is refused 538."""
    handler = MsaHandler(msa.factory)
    server = await asyncio.get_running_loop().create_server(
        implicit_tls_smtp_factory(handler), host="127.0.0.1", port=0
    )
    try:
        port = server.sockets[0].getsockname()[1]
        async with aiosmtplib.SMTP(hostname="127.0.0.1", port=port) as client:
            await client.ehlo()
            assert not client.supports_extension("auth")
            assert (await client.execute_command(b"AUTH", b"PLAIN")).code == 538
    finally:
        server.close()
        await server.wait_closed()


@pytest.mark.parametrize("guarded", [False, True])
async def test_http_probe_on_implicit_tls_hanging_up_logs_no_traceback(
    msa: Msa, caplog: pytest.LogCaptureFixture, guarded: bool
) -> None:
    """A scanner sends 'GET /' to 465 and hangs up: no ERROR/traceback is logged."""
    from pyexchangeserver.smtp.limits import SmtpGuard

    handler = MsaHandler(msa.factory, guard=SmtpGuard() if guarded else None)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    trustme.CA().issue_cert("localhost", "127.0.0.1").configure_cert(ctx)
    server = await asyncio.get_running_loop().create_server(
        implicit_tls_smtp_factory(handler), host="127.0.0.1", port=0, ssl=ctx
    )
    try:
        port = server.sockets[0].getsockname()[1]
        with caplog.at_level("DEBUG"):
            for _ in range(5):
                _reader, writer = await asyncio.open_connection(
                    "127.0.0.1", port, ssl=_insecure_ctx()
                )
                writer.write(b"GET / HTTP/1.1\r\n\r\n")
                await writer.drain()
                writer.transport.abort()  # hang up without reading the greeting or the 500s
                await asyncio.sleep(0.05)
            await asyncio.sleep(0.2)
    finally:
        server.close()
        await server.wait_closed()
    assert not [r for r in caplog.records if r.levelno >= 40 or r.exc_info]


async def test_push_on_a_dead_ssl_transport_is_absorbed() -> None:
    """The exact production failure: AttributeError '_write_appdata' from sslproto."""
    from pyexchangeserver.smtp.diagnostics import ClosedPeerMixin

    class _T:
        def is_closing(self) -> bool:
            return False

        def close(self) -> None:
            self.closed = True

    class _Base:
        transport = _T()

        async def push(self, status: str) -> None:
            raise AttributeError("'NoneType' object has no attribute '_write_appdata'")

    class _S(ClosedPeerMixin, _Base):
        pass

    s = _S()
    await s.push("500 Error: bad syntax")
    assert s.transport.closed  # type: ignore[attr-defined]

    class _Other(ClosedPeerMixin, _Base):
        async def push(self, status: str) -> None:  # noqa: ARG002
            raise AttributeError("something else")

    class _O(_Other):
        pass

    # a real error is NOT swallowed: use a base whose push raises an unrelated AttributeError
    class _Base2:
        transport = _T()

        async def push(self, status: str) -> None:
            raise AttributeError("something else")

    class _S2(ClosedPeerMixin, _Base2):
        pass

    with pytest.raises(AttributeError):
        await _S2().push("x")


async def test_587_still_refuses_auth_before_starttls(msa: Msa) -> None:
    async with aiosmtplib.SMTP(
        hostname="127.0.0.1", port=msa.submission_port, start_tls=False
    ) as client:
        await client.ehlo()
        assert not client.supports_extension("auth")
        assert (await client.execute_command(b"AUTH", b"PLAIN")).code == 538
