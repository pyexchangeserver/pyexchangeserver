"""The implicit-TLS port (465) lets a connection in before it spends TLS on it.

``ImplicitTLSListener`` binds 465 as plain TCP: the connection guard admits a connection on the
raw socket, a cap bounds the handshakes in progress whatever their addresses, and
``loop.start_tls`` runs the handshake under a 10 s timeout. The failing-first tests of the finding
are ``tests/security/ops/test_ops_idle_connections_unguarded.py`` (silent connections are
admitted before any TLS state, and dropped early) and
``tests/security/dos/test_dos_implicit_tls_handshake_timeout.py``. This file covers the rest
of what the fix promises: the global cap, a real client still submitting mail end to end, a
connection counted once, the certificate reload reaching 465 as it reaches 25 and 587, and a
scanner leaving no error behind.

Like ``tests/server/test_longpoll_shutdown.py`` it drives the listeners ``main()`` really binds
(``web.run_app`` captured, the start-up hooks run by an ``AppRunner``; nothing is re-implemented).
The one departure from production is the guard, built with ``exempt_loopback=False`` (loopback is
never limited in production, and every test client is on loopback).
"""

from __future__ import annotations

import asyncio
import contextlib
import gc
import logging
import os
import socket
import ssl
import time
import weakref
from asyncio import sslproto
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from email.message import EmailMessage
from pathlib import Path
from typing import Any

import aiosmtplib
import pytest
import trustme
from aiohttp import web
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver import __main__ as server_main
from pyexchangeserver.smtp import msa as msa_module
from pyexchangeserver.smtp.limits import (
    LOG_INTERVAL,
    MAX_TLS_HANDSHAKES,
    TLS_HANDSHAKE_TIMEOUT,
    SmtpGuard,
    SmtpLimits,
)
from pyexchangeserver.smtp.msa import ImplicitTLSListener, MsaHandler
from pyexchangeserver.store import (
    Folder,
    Item,
    Mailbox,
    SpecialFolder,
    User,
    create_db_engine,
    create_session_factory,
    create_user,
    session_scope,
)

HOST = "127.0.0.1"
#: How long a connection that the server is going to answer or close gets to do so.
SETTLE = 0.5
#: The cap on handshakes in progress in the tests that fill it.
CAP = 5


@dataclass
class Served:
    port_25: int
    port_587: int
    port_465: int
    #: ``None`` when the limits are switched off (``PYEXCHANGE_SMTP_LIMITS=0``).
    guard: SmtpGuard | None
    #: The listener ``main()`` built for 465.
    listener: ImplicitTLSListener
    #: Trusts the CA of the server's certificate.
    client_ctx: ssl.SSLContext
    #: The server's database (users, mailboxes), opened after ``main()`` created it.
    factory: sessionmaker[Session]
    cert: Path
    key: Path
    #: Every server-side ``SSLProtocol`` built (each pins a 256 KiB buffer while it is alive).
    tls_states: weakref.WeakSet[sslproto.SSLProtocol]
    #: The ``ssl_handshake_timeout`` of each of them, in the order they were built.
    handshake_timeouts: list[float | None]

    def open_connections(self) -> int:
        """What the guard counts as open from the test address (0 with the limits off)."""
        return self.guard.open_connections(HOST) if self.guard is not None else 0


def _free_ports(count: int) -> list[int]:
    socks = [socket.socket() for _ in range(count)]
    try:
        for sock in socks:
            sock.bind((HOST, 0))
        return [sock.getsockname()[1] for sock in socks]
    finally:
        for sock in socks:
            sock.close()


def _insecure_ctx() -> ssl.SSLContext:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


@contextlib.asynccontextmanager
async def _served(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, env: dict[str, str] | None = None
) -> AsyncIterator[Served]:
    """The listeners ``main()`` binds on 25, 587 and 465 (loopback, ephemeral ports).

    ``env`` adds or overrides ``PYEXCHANGE_*`` settings."""
    for name in [n for n in os.environ if n.startswith("PYEXCHANGE_")]:
        monkeypatch.delenv(name)
    ca = trustme.CA()
    leaf = ca.issue_cert("localhost", HOST)
    cert, key = tmp_path / "cert.pem", tmp_path / "key.pem"
    leaf.private_key_and_cert_chain_pem.write_to_path(str(cert))
    leaf.private_key_pem.write_to_path(str(key))
    client_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ca.configure_trust(client_ctx)
    port_25, port_587, port_465 = _free_ports(3)
    database_url = f"sqlite+pysqlite:///{tmp_path / 'sec1.db'}"
    settings = {
        "DATABASE_URL": database_url,
        "TLS_CERT": str(cert),
        "TLS_KEY": str(key),
        "HELO_NAME": "mail.example.test",
        "SMTP_HOST": HOST,
        "SMTP_PORT": str(port_25),
        "MSA_HOST": HOST,
        "MSA_SUBMISSION_PORT": str(port_587),
        "MSA_SMTPS_PORT": str(port_465),
        "SMTP_CONNECTIONS_PER_MINUTE": "100000",
        **(env or {}),
    }
    for name, value in settings.items():
        monkeypatch.setenv(f"PYEXCHANGE_{name}", value)
    monkeypatch.setattr(server_main, "_configure_logging", lambda _config: None)
    captured: list[web.Application] = []
    monkeypatch.setattr(server_main.web, "run_app", lambda app, **_kw: captured.append(app))

    guards: list[SmtpGuard] = []

    def guard_from_config(cls: type[SmtpGuard], config: object) -> SmtpGuard | None:
        limits = SmtpLimits.from_config(config)  # ty: ignore[invalid-argument-type]
        guard = cls(limits, exempt_loopback=False) if limits.enabled else None
        if guard is not None:
            guards.append(guard)
        return guard

    monkeypatch.setattr(SmtpGuard, "from_config", classmethod(guard_from_config))

    listeners: list[ImplicitTLSListener] = []
    real_listener = server_main.ImplicitTLSListener

    def recording_listener(*args: Any, **kwargs: Any) -> ImplicitTLSListener:
        listener = real_listener(*args, **kwargs)
        listeners.append(listener)
        return listener

    monkeypatch.setattr(server_main, "ImplicitTLSListener", recording_listener)

    tls_states: weakref.WeakSet[sslproto.SSLProtocol] = weakref.WeakSet()
    handshake_timeouts: list[float | None] = []
    real_init = sslproto.SSLProtocol.__init__

    def recording_init(self: sslproto.SSLProtocol, *args: object, **kwargs: object) -> None:
        real_init(self, *args, **kwargs)  # ty: ignore[invalid-argument-type]
        if self._server_side:
            tls_states.add(self)
            handshake_timeouts.append(self._ssl_handshake_timeout)

    monkeypatch.setattr(sslproto.SSLProtocol, "__init__", recording_init)

    assert server_main.main([]) == 0
    (app,) = captured
    runner = web.AppRunner(app)
    await runner.setup()  # runs the startup hooks: the SMTP / MSA binds
    engine = create_db_engine(database_url)
    try:
        assert len(listeners) == 1, f"harness: {len(listeners)} 465 listeners built, want one"
        assert len(guards) <= 1, "harness: every listener must share one SmtpGuard"
        yield Served(
            port_25,
            port_587,
            port_465,
            guards[0] if guards else None,
            listeners[0],
            client_ctx,
            create_session_factory(engine),
            cert,
            key,
            tls_states,
            handshake_timeouts,
        )
    finally:
        await runner.cleanup()
        engine.dispose()


async def _until(condition: Callable[[], bool], seconds: float = 5.0) -> bool:
    deadline = asyncio.get_running_loop().time() + seconds
    while asyncio.get_running_loop().time() < deadline:
        if condition():
            return True
        await asyncio.sleep(0.01)
    return condition()


async def _fate(reader: asyncio.StreamReader, settle: float = SETTLE) -> str:
    """``held`` = the server neither answered nor closed within ``settle``."""
    try:
        data = await asyncio.wait_for(reader.read(1), settle)
    except TimeoutError:
        return "held"
    except ConnectionError:
        return "closed"
    return "answered" if data else "closed"


async def _silent_connections(
    port: int, count: int
) -> list[tuple[asyncio.StreamReader, asyncio.StreamWriter]]:
    """``count`` TCP connections to ``port`` that never start a TLS handshake."""
    return [await asyncio.open_connection(HOST, port) for _ in range(count)]


def _close_all(connections: list[tuple[asyncio.StreamReader, asyncio.StreamWriter]]) -> None:
    for _reader, writer in connections:
        writer.close()


def _smtps(served: Served, **kwargs: Any) -> aiosmtplib.SMTP:
    """An aiosmtplib client of the 465 listener that trusts the server's certificate."""
    return aiosmtplib.SMTP(
        hostname=HOST, port=served.port_465, use_tls=True, tls_context=served.client_ctx, **kwargs
    )


def _inbox_subjects(factory: sessionmaker[Session], address: str) -> list[str]:
    with session_scope(factory) as session:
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
        return [
            i.subject or "" for i in session.scalars(select(Item).where(Item.folder_id == inbox.id))
        ]


def _message(*, from_: str, to: str, subject: str) -> bytes:
    msg = EmailMessage()
    msg["From"] = from_
    msg["To"] = to
    msg["Subject"] = subject
    msg.set_content("hello")
    return msg.as_bytes()


# --------------------------------------------------------------------------- #
# The numbers
# --------------------------------------------------------------------------- #


def test_the_numbers_keep_their_promises() -> None:
    """A handshake gets at most 10 s, and with the default of 10 connections
    per address no one address can fill the cap on handshakes in progress."""
    assert 0 < TLS_HANDSHAKE_TIMEOUT <= 10.0
    assert SmtpLimits().max_connections < MAX_TLS_HANDSHAKES


def test_the_listener_takes_its_numbers_from_the_constants(
    factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Read when the listener is built (a test, or ``main()``, can patch them), overridable."""
    handler = MsaHandler(factory)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    monkeypatch.setattr(msa_module, "MAX_TLS_HANDSHAKES", 7)
    monkeypatch.setattr(msa_module, "TLS_HANDSHAKE_TIMEOUT", 1.5)
    listener = ImplicitTLSListener(handler, ctx)
    assert (listener.max_handshakes, listener.handshake_timeout) == (7, 1.5)
    listener = ImplicitTLSListener(handler, ctx, handshake_timeout=3.0, max_handshakes=9)
    assert (listener.max_handshakes, listener.handshake_timeout) == (9, 3.0)


async def test_the_465_handshake_runs_under_the_short_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The handshake timeout against the listener ``main()`` builds: the ``ssl_handshake_timeout``
    asyncio applies to a 465 connection, read off the ``SSLProtocol`` it creates, is the short one
    (asyncio's own default, which the old ``create_server(ssl=)`` bind left in force, is 60 s)."""
    async with _served(tmp_path, monkeypatch) as served:
        _reader, writer = await asyncio.open_connection(HOST, served.port_465)
        assert await _until(lambda: bool(served.handshake_timeouts))
        writer.close()
    assert served.handshake_timeouts == [TLS_HANDSHAKE_TIMEOUT]


async def test_a_stalled_handshake_is_dropped_and_its_places_come_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The timeout is enforced (patched short here), the connection is closed, and both the
    guard's place and the handshake place are given back."""
    monkeypatch.setattr(msa_module, "TLS_HANDSHAKE_TIMEOUT", 0.4)
    monkeypatch.setattr(msa_module, "MAX_TLS_HANDSHAKES", 2)
    async with _served(tmp_path, monkeypatch) as served:
        silent = await _silent_connections(served.port_465, 2)
        assert await _until(lambda: served.listener.handshaking == 2)
        fates = await asyncio.gather(*(_fate(reader, settle=5.0) for reader, _writer in silent))
        assert fates == ["closed", "closed"]
        assert await _until(lambda: served.listener.handshaking == 0)
        assert served.guard is not None
        assert await _until(lambda: served.open_connections() == 0)
        _close_all(silent)
        async with _smtps(served) as client:  # and a real client is served again
            await client.ehlo()


# --------------------------------------------------------------------------- #
# The global cap on connections in their handshake
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("guarded", [False, True], ids=["limits-off", "limits-on"])
async def test_no_more_than_the_cap_are_in_their_handshake_whatever_the_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, guarded: bool
) -> None:
    """Silent connections beyond the cap are closed at once, before any TLS state, with the
    per-address limit out of the way (off, or raised above the cap): the cap alone holds. The
    places come back when the held connections go, so the cap does not leak."""
    monkeypatch.setattr(msa_module, "MAX_TLS_HANDSHAKES", CAP)
    env = {"SMTP_MAX_CONNECTIONS": "1000"} if guarded else {"SMTP_LIMITS": "0"}
    extra = 4
    with caplog.at_level(logging.INFO, logger="pyexchangeserver"):
        async with _served(tmp_path, monkeypatch, env=env) as served:
            assert (served.guard is not None) is guarded
            assert served.listener.max_handshakes == CAP
            for round_ in (1, 2):
                flood = await _silent_connections(served.port_465, CAP + extra)
                # the first CAP are let in (and held); the rest are turned away, given time to be
                fates = await asyncio.gather(
                    *(
                        _fate(reader, settle=SETTLE if place < CAP else 5.0)
                        for place, (reader, _writer) in enumerate(flood)
                    )
                )
                gc.collect()
                assert (fates.count("held"), fates.count("closed")) == (CAP, extra), fates
                assert served.listener.handshaking == CAP
                if round_ == 1:
                    assert len(served.tls_states) <= CAP, "the surplus got a TLS layer"
                if served.guard is not None:  # a connection refused by the cap is handed back
                    assert served.guard.open_connections(HOST) == CAP
                _close_all(flood)
                assert await _until(lambda: served.listener.handshaking == 0)
                assert await _until(lambda: served.open_connections() == 0)
            # and the listener serves as before
            async with _smtps(served) as client:
                await client.ehlo()
                assert client.supports_extension("auth")
    refusals = [
        r for r in caplog.records if "TLS handshakes are already in progress" in r.getMessage()
    ]
    assert len(refusals) == 1, "eight refusals, one INFO line a minute"
    assert f"{CAP} TLS handshakes" in refusals[0].getMessage()


def test_refusals_are_logged_once_a_minute_with_the_rest_counted(
    factory: sessionmaker[Session], caplog: pytest.LogCaptureFixture
) -> None:
    now = [1000.0]
    listener = ImplicitTLSListener(
        MsaHandler(factory),
        ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER),
        max_handshakes=7,
        clock=lambda: now[0],
    )
    with caplog.at_level(logging.INFO, logger="pyexchangeserver"):
        for _ in range(3):
            listener.note_refused()
        now[0] += LOG_INTERVAL + 1
        listener.note_refused()
    lines = [r.getMessage() for r in caplog.records if "already in progress" in r.getMessage()]
    assert len(lines) == 2
    assert "7 TLS handshakes" in lines[0] and "suppressed" not in lines[0]
    assert "2 similar refusals suppressed" in lines[1]


# --------------------------------------------------------------------------- #
# A real client, end to end
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("guarded", [True, False], ids=["limits-on", "limits-off"])
async def test_a_real_implicit_tls_client_authenticates_and_submits_mail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, guarded: bool
) -> None:
    """The whole path of a mail client on 465 as before: TLS from the first byte, EHLO advertises
    AUTH, an unauthenticated MAIL FROM is still refused 530, and after AUTH the message lands in
    the recipient's Inbox."""
    async with _served(tmp_path, monkeypatch, env=None if guarded else {"SMTP_LIMITS": "0"}) as s:
        assert (s.guard is not None) is guarded
        with session_scope(s.factory) as session:
            create_user(session, "alice@example.com", "pw")
            create_user(session, "bob@example.com", "pw")
        async with _smtps(s) as client:
            await client.ehlo()
            assert client.supports_extension("auth")
            with pytest.raises(aiosmtplib.SMTPSenderRefused) as refused:
                await client.mail("alice@example.com")
            assert refused.value.code == 530  # never an open relay
            assert (await client.login("alice@example.com", "pw")).code == 235
            await client.sendmail(
                "alice@example.com",
                ["bob@example.com"],
                _message(from_="alice@example.com", to="bob@example.com", subject="Over 465"),
            )
        assert _inbox_subjects(s.factory, "bob@example.com") == ["Over 465"]
        assert await _until(lambda: s.open_connections() == 0)
        assert s.listener.handshaking == 0


async def test_a_client_hello_that_arrives_before_the_upgrade_starts_is_not_lost(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A TLS client speaks first, at connect. The raw protocol must not read its ClientHello (it
    would take TLS bytes for plaintext): the upgrade is held back here so the bytes are certainly
    in the socket before it starts, and the handshake still completes."""
    real_handshake = msa_module._RawConnection._handshake  # noqa: SLF001

    async def late_handshake(self: msa_module._RawConnection, transport: Any) -> None:  # noqa: SLF001
        await asyncio.sleep(0.3)
        await real_handshake(self, transport)

    monkeypatch.setattr(msa_module._RawConnection, "_handshake", late_handshake)  # noqa: SLF001
    async with _served(tmp_path, monkeypatch) as served, _smtps(served, timeout=5) as client:
        await client.ehlo()
        assert client.supports_extension("auth")


# --------------------------------------------------------------------------- #
# Counted once
# --------------------------------------------------------------------------- #


async def test_a_connection_is_counted_once_not_twice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The guard admits on the raw socket and the SMTP object takes that state over. Counted twice,
    a limit of one connection would refuse even the first client (its own second count); counted
    once, the first is served and holds exactly one place."""
    async with _served(tmp_path, monkeypatch, env={"SMTP_MAX_CONNECTIONS": "1"}) as served:
        guard = served.guard
        assert guard is not None
        first = _smtps(served)
        await first.connect()
        await first.ehlo()
        assert guard.open_connections(HOST) == 1
        # the one place is taken: the next client is turned away before TLS, and is not counted
        with pytest.raises((aiosmtplib.SMTPException, OSError)):
            await _smtps(served).connect()
        assert guard.open_connections(HOST) == 1
        await first.quit()
        assert await _until(lambda: guard.open_connections(HOST) == 0)
        again = _smtps(served)  # and the place is free again
        await again.connect()
        await again.ehlo()
        assert guard.open_connections(HOST) == 1
        await again.quit()
        assert await _until(lambda: guard.open_connections(HOST) == 0)
        assert served.listener.handshaking == 0


async def test_a_connection_that_fails_its_handshake_is_released_exactly_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every way a handshake can end badly gives back the place it took and no more: while one
    client sits in a session, a stream of failures (garbage, silence, a client that does not trust
    the certificate) never changes the count of one, and the cap's count returns to zero."""
    async with _served(tmp_path, monkeypatch, env={"SMTP_MAX_CONNECTIONS": "50"}) as served:
        guard = served.guard
        assert guard is not None
        holder = _smtps(served)
        await holder.connect()
        await holder.ehlo()
        assert guard.open_connections(HOST) == 1

        for _ in range(3):  # not TLS at all
            _reader, writer = await asyncio.open_connection(HOST, served.port_465)
            writer.write(b"GET / HTTP/1.1\r\nHost: x\r\n\r\n")
            await writer.drain()
            writer.close()
        silent = await _silent_connections(served.port_465, 3)  # connect and go away
        _close_all(silent)
        other_ca = trustme.CA()
        distrustful = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        other_ca.configure_trust(distrustful)
        for _ in range(2):  # the client rejects our certificate
            with pytest.raises((aiosmtplib.SMTPException, OSError)):
                await aiosmtplib.SMTP(
                    hostname=HOST, port=served.port_465, use_tls=True, tls_context=distrustful
                ).connect()

        assert await _until(lambda: served.listener.handshaking == 0)
        await asyncio.sleep(0.1)
        assert guard.open_connections(HOST) == 1  # the holder's place, nobody else's
        await holder.quit()
        assert await _until(lambda: guard.open_connections(HOST) == 0)


# --------------------------------------------------------------------------- #
# The certificate reload reaches 465 as it reaches 25 and 587
# --------------------------------------------------------------------------- #


async def _peer_der_implicit(port: int) -> bytes:
    _reader, writer = await asyncio.open_connection(HOST, port, ssl=_insecure_ctx())
    der = writer.get_extra_info("ssl_object").getpeercert(binary_form=True)
    writer.transport.abort()
    return der


async def _peer_der_starttls(port: int) -> bytes:
    client = aiosmtplib.SMTP(hostname=HOST, port=port, start_tls=True, tls_context=_insecure_ctx())
    await client.connect()
    try:
        return client.get_transport_info("ssl_object").getpeercert(binary_form=True)
    finally:
        await client.quit()


def _replace_atomically(path: Path, data: bytes) -> None:
    staged = path.with_name(path.name + ".new")
    staged.write_bytes(data)
    for attempt in range(50):
        try:
            os.replace(staged, path)
            return
        except PermissionError:  # Windows: the watcher has the file open for a moment
            if attempt == 49:
                raise
            time.sleep(0.02)


async def test_the_465_listener_serves_a_renewed_certificate_like_25_and_587(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One context serves 25, 587 and 465, and the reload (every ``TLS_RELOAD_INTERVAL``, hourly in
    production, 50 ms here) renews it in place: a handshake after a renewal gets the new
    certificate on all three, a session opened before it carries on."""
    async with _served(tmp_path, monkeypatch, env={"TLS_RELOAD_INTERVAL": "0.05"}) as served:
        old = _smtps(served)
        await old.connect()
        await old.ehlo()
        before = old.get_transport_info("ssl_object").getpeercert(binary_form=True)
        assert before
        assert await _peer_der_starttls(served.port_587) == before
        assert await _peer_der_starttls(served.port_25) == before

        renewed = trustme.CA().issue_cert("localhost", HOST)
        new_der = ssl.PEM_cert_to_DER_cert(renewed.cert_chain_pems[0].bytes().decode("ascii"))
        assert new_der != before
        _replace_atomically(served.key, renewed.private_key_pem.bytes())
        _replace_atomically(served.cert, renewed.private_key_and_cert_chain_pem.bytes())

        async def renewed_on_465() -> bool:
            return await _peer_der_implicit(served.port_465) == new_der

        for _ in range(200):
            if await renewed_on_465():
                break
            await asyncio.sleep(0.05)
        else:
            pytest.fail("465 never served the renewed certificate")
        assert await _peer_der_starttls(served.port_587) == new_der
        assert await _peer_der_starttls(served.port_25) == new_der
        assert (await old.noop()).code == 250  # the session opened before the renewal carries on
        await old.quit()


# --------------------------------------------------------------------------- #
# What a scanner can do
# --------------------------------------------------------------------------- #


async def test_a_client_that_closes_in_the_flight_that_ends_its_handshake_causes_no_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """TLS 1.3: the client's Finished and its close_notify can arrive in one read. ``start_tls``
    treats its protocol as already made, so the TLS layer reports the close the moment the
    handshake ends, before the SMTP object has its ``connection_made`` (aiosmtpd asserts a session
    in ``eof_received``). The listener holds the event back and replays it: no error, and the
    places are given back."""
    closes: list[bool] = []
    real_eof = msa_module._RawConnection.eof_received  # noqa: SLF001

    def recording_eof(self: msa_module._RawConnection) -> bool | None:  # noqa: SLF001
        closes.append(True)
        return real_eof(self)

    monkeypatch.setattr(msa_module._RawConnection, "eof_received", recording_eof)  # noqa: SLF001
    with caplog.at_level(logging.DEBUG):
        async with _served(tmp_path, monkeypatch, env={"SMTP_MAX_CONNECTIONS": "50"}) as served:
            incoming, outgoing = ssl.MemoryBIO(), ssl.MemoryBIO()
            # TLS 1.3 only: in 1.2 the client's Finished comes before the server's, so the close
            # could never share a flight with it.
            served.client_ctx.minimum_version = ssl.TLSVersion.TLSv1_3
            tls = served.client_ctx.wrap_bio(incoming, outgoing, server_hostname=HOST)
            reader, writer = await asyncio.open_connection(HOST, served.port_465)
            while True:
                try:
                    tls.do_handshake()
                except ssl.SSLWantReadError:
                    writer.write(outgoing.read())
                    await writer.drain()
                    data = await asyncio.wait_for(reader.read(65536), 5)
                    assert data, "the server closed during the handshake"
                    incoming.write(data)
                else:
                    break
            flight = outgoing.read()  # the client's Finished ...
            with contextlib.suppress(ssl.SSLWantReadError):
                tls.unwrap()
            flight += outgoing.read()  # ... and its close_notify right behind it
            writer.write(flight)
            await writer.drain()
            assert await _until(lambda: served.listener.handshaking == 0)
            assert await _until(lambda: served.open_connections() == 0)
            writer.transport.abort()
            await asyncio.sleep(0.2)
    assert closes == [True], "the harness did not produce a close before the SMTP object was made"
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR or r.exc_info], [
        r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR
    ]


@pytest.mark.parametrize("tls_first", [False, True], ids=["http-in-the-clear", "http-over-tls"])
async def test_a_scanner_that_sends_http_to_465_leaves_no_error_behind(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    tls_first: bool,
) -> None:
    """A scanner on the new bind: it sends ``GET /`` to 465 (before or after a
    handshake) and hangs up. Nothing at ERROR, no traceback, and every place comes back."""
    with caplog.at_level(logging.DEBUG):
        async with _served(tmp_path, monkeypatch, env={"SMTP_MAX_CONNECTIONS": "50"}) as served:
            for _ in range(5):
                if tls_first:
                    _reader, writer = await asyncio.open_connection(
                        HOST, served.port_465, ssl=_insecure_ctx()
                    )
                else:
                    _reader, writer = await asyncio.open_connection(HOST, served.port_465)
                writer.write(b"GET / HTTP/1.1\r\n\r\n")
                await writer.drain()
                writer.transport.abort()  # hang up without reading the greeting or the 500s
                await asyncio.sleep(0.05)
            assert await _until(lambda: served.listener.handshaking == 0)
            assert await _until(lambda: served.open_connections() == 0)
            await asyncio.sleep(0.2)
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR or r.exc_info], [
        r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR
    ]
