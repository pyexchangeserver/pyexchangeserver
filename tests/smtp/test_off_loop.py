"""The outbound relay's DKIM signing runs off the event loop.

It ran on the asyncio loop that also serves SMTP and HTTP: ``dkim.sign`` of a 32 MB message costs
~0.8 s, so a big message stalled every other connection for that long. (The IMAP
SEARCH was moved off the loop too; IMAP has since been removed, and its tests with it.)

The tests pin that the work runs on another thread and that the loop keeps ticking while it does
(a 5 ms ticker never sees a long gap), with a stand-in that blocks without holding the GIL so the
assertion measures the loop and not the machine; the results of the real code are checked as well.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import threading
import time
from datetime import UTC, datetime
from pathlib import Path

import dkim
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.smtp.outbound import (
    Disposition,
    OutboundRelay,
    RecipientOutcome,
    make_dkim_signer,
)
from pyexchangeserver.store import (
    Mailbox,
    OutboundMessage,
    OutboundState,
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)

ALICE = "alice@example.com"

#: The longest the loop may go without running a 5 ms timer while the work (>= 0.8 s of blocking)
#: is under way. On the loop it would be the whole 0.8 s; on a loaded 2-CPU box a worker thread
#: costs the loop a few dozen ms at the very worst.
MAX_LOOP_GAP = 0.3


class _Ticker:
    """A 5 ms timer on the running loop that records the longest gap between two of its ticks."""

    def __init__(self) -> None:
        self.max_gap = 0.0
        self.ticks = 0
        self._stop = asyncio.Event()
        self._task: asyncio.Task[None] | None = None

    async def _run(self) -> None:
        last = time.perf_counter()
        while not self._stop.is_set():
            await asyncio.sleep(0.005)
            now = time.perf_counter()
            self.max_gap = max(self.max_gap, now - last)
            self.ticks += 1
            last = now

    async def __aenter__(self) -> _Ticker:
        self._task = asyncio.create_task(self._run())
        await asyncio.sleep(0.05)  # let it get going
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await asyncio.sleep(0.02)
        self._stop.set()
        assert self._task is not None
        await self._task


def _rsa_pem() -> tuple[bytes, bytes]:
    key = rsa.generate_private_key(public_exponent=65537, key_size=1024)
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.TraditionalOpenSSL,
        serialization.NoEncryption(),
    )
    public = key.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    return pem, b"v=DKIM1; k=rsa; p=" + base64.b64encode(public)


# --------------------------------------------------------------------------- #
# Outbound relay: DKIM signing
# --------------------------------------------------------------------------- #


def _mime(body: bytes = b"hello\r\n", subject: str = "k4") -> bytes:
    return (
        b"From: alice@example.com\r\nTo: bob@remote.example\r\n"
        b"Subject: " + subject.encode() + b"\r\n"
        b"Message-ID: <k4@example.com>\r\nDate: Fri, 16 Oct 2026 04:00:00 +0000\r\n\r\n" + body
    )


@pytest.fixture
def factory(tmp_path: Path) -> sessionmaker[Session]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'k4.db'}")
    init_schema(engine)
    session_factory = create_session_factory(engine)
    with session_scope(session_factory) as session:
        create_user(session, ALICE, "pw")
    return session_factory


def _queue(factory: sessionmaker[Session], mime: bytes) -> None:
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        session.add(
            OutboundMessage(
                mailbox_id=mailbox.id,
                envelope_from=ALICE,
                envelope_to=json.dumps(["bob@remote.example"]),
                mime_blob=mime,
                state=OutboundState.QUEUED,
                next_attempt_at=datetime.now(UTC),
                recipient_status=None,
            )
        )


class _Wire:
    """A Sender that records what the relay hands it."""

    def __init__(self) -> None:
        self.payloads: list[bytes] = []

    async def __call__(
        self, sender: str, recipients: list[str], payload: bytes
    ) -> dict[str, RecipientOutcome]:
        self.payloads.append(payload)
        return {r: RecipientOutcome(Disposition.ACCEPTED) for r in recipients}


async def test_k4_the_signer_runs_on_a_worker_thread(factory: sessionmaker[Session]) -> None:
    _queue(factory, _mime())
    threads: list[int] = []

    def signer(mime: bytes) -> bytes:
        threads.append(threading.get_ident())
        return b"X-Signed: yes\r\n" + mime

    wire = _Wire()
    relay = OutboundRelay(factory, wire, dkim_signer=signer)

    assert await relay.process_once() == 1

    assert threads and threads[0] != threading.get_ident()
    assert wire.payloads == [b"X-Signed: yes\r\n" + _mime()]  # what the signer returned is sent


async def test_k4_the_loop_keeps_answering_while_a_big_message_is_signed(
    factory: sessionmaker[Session],
) -> None:
    _queue(factory, _mime())

    def slow_signer(mime: bytes) -> bytes:
        time.sleep(0.8)  # a 32 MB message: dkimpy's canonicalization and hashing
        return mime

    relay = OutboundRelay(factory, _Wire(), dkim_signer=slow_signer)
    started = time.perf_counter()
    async with _Ticker() as ticker:
        assert await relay.process_once() == 1
    assert time.perf_counter() - started >= 0.8  # the signer really did run to the end

    assert ticker.max_gap < MAX_LOOP_GAP, ticker.max_gap
    assert ticker.ticks > 40


async def test_k4_a_signing_failure_is_still_that_messages_verdict(
    factory: sessionmaker[Session],
) -> None:
    """The off-loop call keeps the existing contract (test_outbound_mx): a raise fails the row
    permanently on its one attempt and the batch goes on."""
    _queue(factory, _mime(subject="poison"))
    _queue(factory, _mime(subject="fine"))

    def signer(mime: bytes) -> bytes:
        if b"Subject: poison" in mime:
            raise TypeError("cannot sign")
        return mime

    wire = _Wire()
    relay = OutboundRelay(factory, wire, dkim_signer=signer, max_attempts=5)

    assert await relay.process_once() == 1

    assert len(wire.payloads) == 1 and b"Subject: fine" in wire.payloads[0]
    with session_scope(factory) as session:
        poison, fine = session.scalars(select(OutboundMessage).order_by(OutboundMessage.id)).all()
        assert (poison.state, poison.attempts) == (OutboundState.FAILED, 1)
        assert poison.last_error is not None and "signing failed" in poison.last_error
        assert fine.state == OutboundState.SENT


async def test_k4_a_real_dkimpy_signature_made_on_the_thread_verifies(
    factory: sessionmaker[Session],
) -> None:
    pem, txt = _rsa_pem()
    body = (base64.b64encode(os.urandom(57)) + b"\r\n") * 40_000  # ~3 MB
    _queue(factory, _mime(body))
    wire = _Wire()
    relay = OutboundRelay(factory, wire, dkim_signer=make_dkim_signer("example.com", "sel", pem))

    assert await relay.process_once() == 1

    (signed,) = wire.payloads
    assert signed.startswith(b"DKIM-Signature:") and signed.endswith(_mime(body))
    assert dkim.verify(signed, dnsfunc=lambda name, timeout=5: txt)
