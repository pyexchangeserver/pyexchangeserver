"""The relay logs each delivery attempt's result, and is woken when a message is queued."""

from __future__ import annotations

import asyncio
import json
import logging
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.__main__ import _dkim_signer
from pyexchangeserver.config import Config
from pyexchangeserver.smtp.outbound import (
    Disposition,
    OutboundRelay,
    RecipientOutcome,
    Sender,
    SessionInfo,
    direct_mx_sender,
    make_dkim_signer,
)
from pyexchangeserver.store import (
    OutboundMessage,
    OutboundState,
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)
from smtp.test_outbound_mx import _DirectStub, _run_stub, _server_tls_context

MIME = (
    b"From: alice@example.net\r\nTo: bob.secret@gmail.com\r\nSubject: Top secret subject\r\n"
    b"Date: Fri, 16 Oct 2026 10:00:00 +0000\r\nMessage-ID: <a@x>\r\n\r\nthe body text\r\n"
)


@pytest.fixture
def factory(tmp_path: Path) -> sessionmaker[Session]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'obs1.db'}")
    init_schema(engine)
    fac = create_session_factory(engine)
    with session_scope(fac) as session:
        create_user(session, "alice@example.com", "pw")
    return fac


def _queue(
    factory: sessionmaker[Session],
    to: list[str],
    *,
    next_attempt_at: datetime | None = None,
) -> int:
    with session_scope(factory) as session:
        row = OutboundMessage(
            mailbox_id=None,
            envelope_from="alice@example.net",
            envelope_to=json.dumps(to),
            mime_blob=MIME,
            state=OutboundState.QUEUED,
            next_attempt_at=next_attempt_at,
        )
        session.add(row)
        session.flush()
        return row.id


def _sender(disposition: Disposition, code: int | None = None, diag: str | None = None) -> Sender:
    async def send(
        envelope_from: str, recipients: list[str], mime: bytes
    ) -> dict[str, RecipientOutcome]:
        info = SessionInfo(
            host="gmail-smtp-in.l.google.com",
            ip="142.250.1.26",
            tls="TLSv1.3",
            reply_code=250,
            reply_text="2.0.0 OK 17 - gsmtp",
            ms=42,
        )
        return {r: RecipientOutcome(disposition, code, diag, info) for r in recipients}

    return send


def _lines(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.getMessage().startswith("outbound:")]


async def test_success_logs_one_info_line_with_every_field(
    factory: sessionmaker[Session], caplog: pytest.LogCaptureFixture
) -> None:
    pem = rsa.generate_private_key(public_exponent=65537, key_size=1024).private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.TraditionalOpenSSL,
        serialization.NoEncryption(),
    )
    row_id = _queue(factory, ["bob.secret@gmail.com", "carol.x@gmail.com"])
    relay = OutboundRelay(
        factory,
        _sender(Disposition.ACCEPTED),
        dkim_signer=make_dkim_signer("example.net", "default", pem),
    )
    with caplog.at_level(logging.INFO, logger="pyexchangeserver"):
        assert await relay.process_once() == 1
    (record,) = _lines(caplog)
    text = record.getMessage()
    assert record.levelno == logging.INFO
    assert f"id={row_id} attempt=1 " in text
    assert "to=gmail.com(2)" in text
    assert "mx=gmail-smtp-in.l.google.com" in text
    assert "ip=142.250.1.26" in text
    assert "tls=TLSv1.3" in text
    assert "dkim=d=example.net/s=default" in text
    assert "result=250 2.0.0" in text
    assert " ms=42" in text
    for private in ("bob.secret", "carol.x", "alice", "secret subject", "body text", "pw"):
        assert private not in text


async def test_unsigned_and_cleartext_are_stated(
    factory: sessionmaker[Session], caplog: pytest.LogCaptureFixture
) -> None:
    async def send(
        envelope_from: str, recipients: list[str], mime: bytes
    ) -> dict[str, RecipientOutcome]:
        info = SessionInfo(host="mx.example.org", ip="192.0.2.5", reply_code=250)
        return {r: RecipientOutcome(Disposition.ACCEPTED, session=info) for r in recipients}

    _queue(factory, ["x@remote.example"])
    with caplog.at_level(logging.INFO, logger="pyexchangeserver"):
        await OutboundRelay(factory, send).process_once()
    (record,) = _lines(caplog)
    assert "tls=no TLS" in record.getMessage()
    assert "dkim=unsigned" in record.getMessage()


async def test_deferral_logs_a_warning_with_the_retry_time(
    factory: sessionmaker[Session], caplog: pytest.LogCaptureFixture
) -> None:
    _queue(factory, ["bob.secret@gmail.com"])
    relay = OutboundRelay(
        factory,
        _sender(Disposition.TRANSIENT, 451, "451 4.7.1 try later, bob.secret@gmail.com greylisted"),
    )
    with caplog.at_level(logging.INFO, logger="pyexchangeserver"):
        await relay.process_once()
    (record,) = _lines(caplog)
    text = record.getMessage()
    assert record.levelno == logging.WARNING
    assert "result=451 4.7.1" in text
    assert "retry_at=" in text
    assert "bob.secret" not in text  # the address in the remote's text is masked
    assert "<addr>" in text


async def test_permanent_failure_logs_a_warning_and_the_dsn(
    factory: sessionmaker[Session], caplog: pytest.LogCaptureFixture
) -> None:
    with session_scope(factory) as session:
        user = create_user(session, "dora@example.com", "pw")
        assert user.mailbox is not None
        mailbox_id = user.mailbox.id
        row = OutboundMessage(
            mailbox_id=mailbox_id,
            envelope_from="dora@example.com",
            envelope_to=json.dumps(["bob.secret@gmail.com"]),
            mime_blob=MIME.replace(b"alice@example.net", b"dora@example.com"),
            state=OutboundState.QUEUED,
        )
        session.add(row)
    relay = OutboundRelay(factory, _sender(Disposition.PERMANENT, 550, "550 5.1.1 no such user"))
    with caplog.at_level(logging.INFO, logger="pyexchangeserver"):
        await relay.process_once()
    (record,) = _lines(caplog)
    text = record.getMessage()
    assert record.levelno == logging.WARNING
    assert "result=550 5.1.1" in text
    assert "dsn=generated" in text
    assert "bob.secret" not in text


async def test_a_hostile_domain_cannot_forge_a_log_line(
    factory: sessionmaker[Session], caplog: pytest.LogCaptureFixture
) -> None:
    _queue(factory, ["a@evil\nHACK: id=999"])
    with caplog.at_level(logging.INFO, logger="pyexchangeserver"):
        await OutboundRelay(factory, _sender(Disposition.ACCEPTED)).process_once()
    for record in _lines(caplog):
        assert "\n" not in record.getMessage()
        assert "to=invalid(1)" in record.getMessage()


async def test_the_real_direct_mx_sender_reports_peer_tls_and_reply(
    factory: sessionmaker[Session], caplog: pytest.LogCaptureFixture
) -> None:
    stub = _DirectStub()
    _queue(factory, ["carol@remote.example"])
    async with _run_stub(stub, tls_context=_server_tls_context()) as port:
        send = direct_mx_sender(
            helo_name="mail.example.net", port=port, resolve=lambda d: ["127.0.0.1"]
        )
        with caplog.at_level(logging.INFO, logger="pyexchangeserver"):
            assert await OutboundRelay(factory, send).process_once() == 1
    (record,) = _lines(caplog)
    text = record.getMessage()
    assert "mx=127.0.0.1 ip=127.0.0.1" in text
    assert "tls=TLSv1." in text
    assert "result=250 -" in text
    assert "carol" not in text


# ---- W1: wake ----------------------------------------------------------------------------


class _Recorder:
    def __init__(self) -> None:
        self.sent: list[list[str]] = []
        self.active = 0
        self.max_active = 0
        self.delay = 0.0

    async def __call__(
        self, envelope_from: str, recipients: list[str], mime: bytes
    ) -> dict[str, RecipientOutcome]:
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        await asyncio.sleep(self.delay)
        self.sent.append(list(recipients))
        self.active -= 1
        return {r: RecipientOutcome(Disposition.ACCEPTED) for r in recipients}


async def _until(predicate, timeout: float = 3.0) -> None:  # noqa: ANN001
    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():
        assert asyncio.get_running_loop().time() < deadline, "timed out"
        await asyncio.sleep(0.01)


async def test_a_queued_message_is_sent_at_once_not_at_the_next_interval(
    factory: sessionmaker[Session],
) -> None:
    rec = _Recorder()
    relay = OutboundRelay(factory, rec)
    task = asyncio.create_task(relay.run(60.0))  # the interval would never fire in the test
    try:
        await asyncio.sleep(0.1)  # first (empty) pass done, now waiting
        started = asyncio.get_running_loop().time()
        _queue(factory, ["one@remote.example"])
        await _until(lambda: rec.sent)
        assert asyncio.get_running_loop().time() - started < 1.0
    finally:
        task.cancel()


async def test_a_commit_from_a_worker_thread_wakes_the_relay(
    factory: sessionmaker[Session],
) -> None:
    rec = _Recorder()
    relay = OutboundRelay(factory, rec)
    task = asyncio.create_task(relay.run(60.0))
    try:
        await asyncio.sleep(0.1)
        thread = threading.Thread(target=lambda: _queue(factory, ["t@remote.example"]))
        thread.start()
        await _until(lambda: rec.sent)
        thread.join()
    finally:
        task.cancel()


async def test_a_rolled_back_enqueue_does_not_wake(factory: sessionmaker[Session]) -> None:
    woken: list[int] = []
    from pyexchangeserver.smtp.outbound import _add_outbound_waker

    class Listener:
        def ping(self) -> None:
            woken.append(1)

    listener = Listener()
    _add_outbound_waker(factory, listener.ping)
    with pytest.raises(RuntimeError), session_scope(factory) as session:
        session.add(
            OutboundMessage(
                envelope_from="a@b.c",
                envelope_to="[]",
                mime_blob=b"x",
                state=OutboundState.QUEUED,
            )
        )
        session.flush()
        raise RuntimeError("boom")
    assert woken == []
    _queue(factory, ["q@remote.example"])
    assert woken == [1]


async def test_a_burst_of_wakes_and_overlapping_passes_never_double_send(
    factory: sessionmaker[Session],
) -> None:
    rec = _Recorder()
    rec.delay = 0.15
    relay = OutboundRelay(factory, rec)
    task = asyncio.create_task(relay.run(60.0))
    try:
        await asyncio.sleep(0.1)
        for i in range(5):
            _queue(factory, [f"m{i}@remote.example"])
        await asyncio.sleep(0.05)
        relay.wake()
        relay.wake()
        # Direct concurrent passes while the loop is mid-pass: serialised, not interleaved.
        await asyncio.gather(relay.process_once(), relay.process_once())
        await _until(lambda: len(rec.sent) >= 5)
        await asyncio.sleep(0.6)
    finally:
        task.cancel()
    flat = [r for batch in rec.sent for r in batch]
    assert sorted(flat) == [f"m{i}@remote.example" for i in range(5)]  # each exactly once
    assert rec.max_active == 1


async def test_a_wake_does_not_retry_a_deferred_message_early(
    factory: sessionmaker[Session],
) -> None:
    rec = _Recorder()
    relay = OutboundRelay(factory, rec)
    later = datetime.now(UTC) + timedelta(hours=1)
    _queue(factory, ["later@remote.example"], next_attempt_at=later)
    task = asyncio.create_task(relay.run(60.0))
    try:
        await asyncio.sleep(0.1)
        _queue(factory, ["now@remote.example"])  # wakes the relay
        await _until(lambda: rec.sent)
        relay.wake()
        await asyncio.sleep(0.2)
    finally:
        task.cancel()
    assert rec.sent == [["now@remote.example"]]


async def test_a_failing_pass_does_not_stop_the_wake_loop(
    factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    rec = _Recorder()
    relay = OutboundRelay(factory, rec)
    original = relay.process_once
    calls = {"n": 0}

    async def flaky() -> int:
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("first pass fails")
        return await original()

    monkeypatch.setattr(relay, "process_once", flaky)
    task = asyncio.create_task(relay.run(60.0))
    try:
        await asyncio.sleep(0.1)
        _queue(factory, ["after@remote.example"])
        await _until(lambda: rec.sent)
    finally:
        task.cancel()


# ---- startup: the DKIM identities that loaded ----------------------------------------------


def _key(path: Path) -> None:
    path.write_bytes(
        rsa.generate_private_key(public_exponent=65537, key_size=1024).private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption(),
        )
    )


def test_startup_logs_the_dkim_identities_that_loaded(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    _key(tmp_path / "a.pem")
    _key(tmp_path / "b.pem")
    config = Config(
        dkim_domain="example.org",
        dkim_selector="default",
        dkim_key_path=tmp_path / "a.pem",
        dkim_keys=(("example.net", "default", tmp_path / "b.pem"),),
    )
    with caplog.at_level(logging.INFO, logger="pyexchangeserver"):
        _dkim_signer(config)
    (record,) = [r for r in caplog.records if r.getMessage().startswith("DKIM signing")]
    assert record.levelno == logging.INFO
    assert record.getMessage() == "DKIM signing: example.org/default (primary), example.net/default"
    assert str(tmp_path) not in record.getMessage()


def test_startup_says_dkim_is_off_when_nothing_loaded(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.INFO, logger="pyexchangeserver"):
        assert _dkim_signer(Config()) is None
    assert [r.getMessage() for r in caplog.records if "DKIM signing" in r.getMessage()] == [
        "DKIM signing: off"
    ]


def test_a_discarded_relay_and_its_factory_are_freed(tmp_path: Path) -> None:
    import gc
    import weakref

    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'gc.db'}")
    init_schema(engine)
    fac = create_session_factory(engine)
    relay = OutboundRelay(fac, _Recorder())
    fac_ref, relay_ref = weakref.ref(fac), weakref.ref(relay)
    with session_scope(fac):
        pass
    del fac, relay
    engine.dispose()
    del engine
    gc.collect()
    assert fac_ref() is None
    assert relay_ref() is None


def test_a_dead_relay_is_not_called_after_a_commit(factory: sessionmaker[Session]) -> None:
    import gc

    relay = OutboundRelay(factory, _Recorder())
    del relay
    gc.collect()
    _queue(factory, ["x@remote.example"])  # a dead callback is skipped, not an error
