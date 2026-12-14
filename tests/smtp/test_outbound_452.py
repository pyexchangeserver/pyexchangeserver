"""A far end that takes few recipients in a transaction ("452 4.5.3 Too many recipients").

Microsoft 365 answers the RCPTs after the first of a transaction with ``452 4.5.3``. [RFC 5321]
section 4.5.3.1.10 says the client then sends the message again, in a new transaction, to the
recipients that got the 452. The relay does so on the same connection, round after round, while a
round delivers to somebody; what is still left after that is the queue's (a transient outcome, the
normal backoff).

These tests are a simulation of that: an aiosmtpd server that behaves like the one in production
(``_Remote``), reached through the relay's own senders and through the real ``OutboundRelay``
worker pass, with the queue row's per-recipient status read back afterwards. What each shows is in
its docstring.
"""

from __future__ import annotations

import asyncio
import json
from collections import Counter
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.message import EmailMessage
from pathlib import Path
from typing import Any

import aiosmtplib
import pytest
from aiosmtpd.smtp import SMTP, Envelope
from aiosmtpd.smtp import Session as SmtpSession
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.smtp import outbound as outbound_module
from pyexchangeserver.smtp.outbound import (
    Disposition,
    OutboundRelay,
    RecipientOutcome,
    _too_many_recipients,
    direct_mx_sender,
    smarthost_sender,
)
from pyexchangeserver.smtp.outstream import StreamedMessage
from pyexchangeserver.store import (
    Mailbox,
    OutboundMessage,
    OutboundState,
    User,
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)

SENDER = "alice@example.com"
DOMAIN = "tenant.example.net"
TOO_MANY = "452 4.5.3 Too many recipients"


def _rcpts(n: int, domain: str = DOMAIN) -> list[str]:
    return [f"user{i:03d}@{domain}" for i in range(n)]


def _message(size: int = 0) -> bytes:
    msg = EmailMessage()
    msg["From"] = SENDER
    msg["To"] = "undisclosed-recipients:;"
    msg["Subject"] = "Quarterly figures"
    msg.set_content("figures attached\n" + ("x" * 70 + "\n") * (size // 71))
    return msg.as_bytes()


@dataclass
class Transaction:
    connection: int
    mail_from: str
    rcpts: list[str]
    content: bytes


@dataclass
class _Remote:
    """A receiving MX that behaves like Microsoft 365 does for a message with many recipients.

    ``per_transaction``: how many RCPTs one transaction takes; the rest get ``452 4.5.3``.
    ``per_connection``: how many RCPTs a connection takes in all (None: no limit); after that every
    RCPT gets the 452 (a round without progress). ``drop_after``: close the connection when the
    client starts a transaction after this many have been delivered on it (the server went away
    between rounds). ``rcpt_answers``: a fixed answer for an address; ``later_answers``: the answer
    from the second time an address is asked about on (a recipient that turns out not to exist).
    """

    per_transaction: int = 1
    per_connection: int | None = None
    drop_after: int | None = None
    rcpt_answers: dict[str, str] = field(default_factory=dict)
    later_answers: dict[str, str] = field(default_factory=dict)
    transactions: list[Transaction] = field(default_factory=list)
    rcpt_commands: list[tuple[int, str]] = field(default_factory=list)
    _sessions: dict[int, int] = field(default_factory=dict)
    _accepted: Counter[int] = field(default_factory=Counter)
    _done: Counter[int] = field(default_factory=Counter)

    def _connection(self, session: SmtpSession) -> int:
        return self._sessions.setdefault(id(session), len(self._sessions) + 1)

    @property
    def connections(self) -> int:
        return len(self._sessions)

    async def handle_MAIL(  # noqa: N802 - aiosmtpd hook name
        self,
        server: SMTP,
        session: SmtpSession,
        envelope: Envelope,
        address: str,
        options: list[str],
    ) -> str:
        conn = self._connection(session)
        if self.drop_after is not None and self._done[conn] >= self.drop_after:
            assert server.transport is not None
            server.transport.close()  # gone: the reply below is never read
            return "250 OK"
        envelope.mail_from = address
        return "250 OK"

    async def handle_RCPT(  # noqa: N802 - aiosmtpd hook name
        self,
        server: SMTP,
        session: SmtpSession,
        envelope: Envelope,
        address: str,
        rcpt_options: list[str],
    ) -> str:
        conn = self._connection(session)
        asked_before = any(a == address for _c, a in self.rcpt_commands)
        self.rcpt_commands.append((conn, address))
        fixed = (self.later_answers if asked_before else {}).get(address) or self.rcpt_answers.get(
            address
        )
        if fixed is not None:
            return fixed
        used_up = self.per_connection is not None and self._accepted[conn] >= self.per_connection
        if len(envelope.rcpt_tos) >= self.per_transaction or used_up:
            return TOO_MANY
        self._accepted[conn] += 1
        envelope.rcpt_tos.append(address)
        return "250 OK"

    async def handle_DATA(  # noqa: N802 - aiosmtpd hook name
        self, server: SMTP, session: SmtpSession, envelope: Envelope
    ) -> str:
        conn = self._connection(session)
        content = envelope.original_content
        assert content is not None
        self.transactions.append(
            Transaction(conn, envelope.mail_from or "", list(envelope.rcpt_tos), content)
        )
        self._done[conn] += 1
        return "250 2.6.0 Queued mail for delivery"

    @property
    def delivered(self) -> list[str]:
        return [r for t in self.transactions for r in t.rcpts]


@asynccontextmanager
async def _serve(remote: _Remote) -> AsyncIterator[int]:
    loop = asyncio.get_running_loop()
    server = await loop.create_server(lambda: SMTP(remote), host="127.0.0.1", port=0)
    try:
        yield server.sockets[0].getsockname()[1]
    finally:
        server.close()
        await server.wait_closed()


def _direct(port: int, **kwargs: Any) -> Any:
    return direct_mx_sender(
        helo_name="relay.example.com", port=port, resolve=lambda _d: ["127.0.0.1"], **kwargs
    )


def _wire(mime: bytes) -> bytes:
    """``mime`` as DATA delivers it (CRLF line ends)."""
    return mime.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")


def _assert_whole_message_each_time(remote: _Remote, mime: bytes) -> None:
    assert remote.transactions
    for t in remote.transactions:
        assert t.content == _wire(mime)
        assert t.mail_from == SENDER


def _count(outcomes: dict[str, RecipientOutcome] | None, disposition: Disposition) -> int:
    assert outcomes is not None
    return sum(1 for o in outcomes.values() if o.disposition is disposition)


# --------------------------------------------------------------------------- #
# The answer that starts a round
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("code", "text", "starts_round"),
    [
        (452, "4.5.3 Too many recipients", True),
        (452, "4.5.3 Your message has too many recipients", True),
        (452, "Too many recipients", True),  # no enhanced code (RFC 5321 plain 452)
        (452, "4.2.2 Mailbox full", False),  # about this recipient: another round cannot help
        (452, "4.3.1 Insufficient system storage", False),
        (451, "4.5.3 Too many recipients", False),  # only 452 is the "not in this transaction"
        (450, "4.2.1 Mailbox busy", False),
        (421, "4.7.0 Try again later", False),
        (552, "5.5.3 Too many recipients", False),
        (550, "5.1.1 no such user", False),
    ],
)
def test_only_a_452_with_the_recipient_count_code_or_none_starts_a_round(
    code: int, text: str, starts_round: bool
) -> None:
    assert _too_many_recipients(aiosmtplib.SMTPResponse(code, text)) is starts_round


# --------------------------------------------------------------------------- #
# The simulation: one relay attempt, one connection, every recipient once
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("n", [1, 2, 6, 150])
async def test_one_attempt_delivers_every_recipient_over_one_connection(n: int) -> None:
    """Like Microsoft 365: the first RCPT of a transaction is accepted, the rest get 452 4.5.3.
    One call of the sender delivers all ``n`` recipients, each exactly once, over one connection,
    with the same message bytes in every transaction."""
    remote = _Remote(per_transaction=1)
    mime = _message()
    rcpts = _rcpts(n)
    async with _serve(remote) as port:
        outcomes = await _direct(port)(SENDER, rcpts, mime)
    assert outcomes is not None
    assert set(outcomes) == set(rcpts)
    assert _count(outcomes, Disposition.ACCEPTED) == n
    assert sorted(remote.delivered) == rcpts  # each exactly once
    assert len(remote.transactions) == n
    assert remote.connections == 1
    _assert_whole_message_each_time(remote, mime)
    # Round k asked for what round k-1 had been refused: a recipient is asked about once for each
    # round up to the one that delivered to it, and never again.
    asked = Counter(a for _c, a in remote.rcpt_commands)
    assert all(asked[r] == (rcpts.index(r) + 1) for r in rcpts)


async def test_a_server_that_takes_two_per_transaction_needs_half_the_rounds() -> None:
    remote = _Remote(per_transaction=2)
    mime = _message()
    rcpts = _rcpts(7)
    async with _serve(remote) as port:
        outcomes = await _direct(port)(SENDER, rcpts, mime)
    assert _count(outcomes, Disposition.ACCEPTED) == 7
    assert [len(t.rcpts) for t in remote.transactions] == [2, 2, 2, 1]
    assert sorted(remote.delivered) == rcpts
    assert remote.connections == 1
    _assert_whole_message_each_time(remote, mime)


async def test_the_smarthost_sender_does_the_same() -> None:
    remote = _Remote(per_transaction=1)
    rcpts = _rcpts(4, "a.example.net")
    async with _serve(remote) as port:
        send = smarthost_sender("127.0.0.1", port, start_tls=False, local_hostname="relay.test")
        outcomes = await send(SENDER, rcpts, _message())
    assert _count(outcomes, Disposition.ACCEPTED) == 4
    assert sorted(remote.delivered) == rcpts
    assert remote.connections == 1


async def test_a_streamed_message_is_read_again_for_each_round() -> None:
    """A message that goes in pieces (a StreamedMessage over the stored copy) is read afresh for
    each transaction: every round carries the whole message, signature first."""
    mime = _message(40_000)
    signature = b"X-Test-Signature: one\r\n"
    reads: list[int] = []

    class Source:
        @property
        def length(self) -> int:
            return len(mime)

        def pieces(self, size: int | None = None) -> Iterator[bytes]:
            reads.append(1)
            step = size or 4096
            for start in range(0, len(mime), step):
                yield mime[start : start + step]

    remote = _Remote(per_transaction=1)
    rcpts = _rcpts(5)
    async with _serve(remote) as port:
        message = StreamedMessage(signature, Source())
        outcomes = await _direct(port)(SENDER, rcpts, message)
    assert _count(outcomes, Disposition.ACCEPTED) == 5
    assert len(remote.transactions) == 5
    assert len(reads) >= 5  # (the header check reads too); each round reads it all again
    for t in remote.transactions:
        assert t.content == _wire(signature + mime)
    assert sorted(remote.delivered) == rcpts


# --------------------------------------------------------------------------- #
# Where the rounds stop
# --------------------------------------------------------------------------- #


async def test_the_server_closing_between_rounds_leaves_the_rest_transient() -> None:
    """The connection is dropped when the third transaction starts: the two recipients delivered
    stay delivered (accepted, never retried), the other four are transient with the 452 for the
    queue to retry."""
    remote = _Remote(per_transaction=1, drop_after=2)
    rcpts = _rcpts(6)
    async with _serve(remote) as port:
        outcomes = await _direct(port)(SENDER, rcpts, _message())
    assert outcomes is not None
    assert set(outcomes) == set(rcpts)
    accepted = {r for r, o in outcomes.items() if o.disposition is Disposition.ACCEPTED}
    assert accepted == set(remote.delivered)
    assert len(accepted) == 2
    for r in rcpts:
        if r not in accepted:
            assert outcomes[r].disposition is Disposition.TRANSIENT
            assert outcomes[r].code == 452
    assert len(remote.delivered) == len(set(remote.delivered))


async def test_a_452_for_every_recipient_is_one_transient_verdict_and_no_rounds() -> None:
    remote = _Remote(per_transaction=0)
    rcpts = _rcpts(4)
    async with _serve(remote) as port:
        outcomes = await _direct(port)(SENDER, rcpts, _message())
    assert outcomes is not None
    assert {o.disposition for o in outcomes.values()} == {Disposition.TRANSIENT}
    assert {o.code for o in outcomes.values()} == {452}
    assert remote.transactions == []
    assert len(remote.rcpt_commands) == 4  # asked once each, no round


async def test_a_round_without_progress_stops() -> None:
    """The connection takes one recipient in all: the second round gets 452 for everyone, so it
    ends there (no third, no more) and the other five wait for the queue."""
    remote = _Remote(per_transaction=1, per_connection=1)
    rcpts = _rcpts(6)
    async with _serve(remote) as port:
        outcomes = await _direct(port)(SENDER, rcpts, _message())
    assert outcomes is not None
    assert _count(outcomes, Disposition.ACCEPTED) == 1
    assert _count(outcomes, Disposition.TRANSIENT) == 5
    assert len(remote.transactions) == 1
    # first transaction: 6 RCPTs; second round: the 5 again, all refused, and that was the end
    assert len(remote.rcpt_commands) == 6 + 5


async def test_the_rounds_are_capped_and_the_rest_is_transient(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(outbound_module, "MAX_EXTRA_ROUNDS", 3)
    remote = _Remote(per_transaction=1)
    rcpts = _rcpts(10)
    async with _serve(remote) as port:
        outcomes = await _direct(port)(SENDER, rcpts, _message())
    assert _count(outcomes, Disposition.ACCEPTED) == 4  # the first transaction and three rounds
    assert _count(outcomes, Disposition.TRANSIENT) == 6
    assert len(remote.transactions) == 4


async def test_the_time_budget_ends_the_rounds(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(outbound_module, "EXTRA_ROUNDS_BUDGET", 0.0)
    remote = _Remote(per_transaction=1)
    async with _serve(remote) as port:
        outcomes = await _direct(port)(SENDER, _rcpts(5), _message())
    assert _count(outcomes, Disposition.ACCEPTED) == 1
    assert _count(outcomes, Disposition.TRANSIENT) == 4
    assert len(remote.transactions) == 1


async def test_only_452_starts_a_round_and_every_other_outcome_is_what_it_was() -> None:
    """One transaction takes one recipient; of the others one is permanent (550), one is a
    different 4xx (451), one is a mailbox-full 452 (4.2.2), the rest are 452 4.5.3. Rounds go on
    for the last group only; the other three keep their verdict and are asked about once."""
    rcpts = _rcpts(7)
    answers = {
        rcpts[1]: "550 5.1.1 no such user",
        rcpts[2]: "451 4.7.1 greylisted",
        rcpts[3]: "452 4.2.2 mailbox full",
    }
    remote = _Remote(per_transaction=1, rcpt_answers=answers)
    async with _serve(remote) as port:
        outcomes = await _direct(port)(SENDER, rcpts, _message())
    assert outcomes is not None
    assert outcomes[rcpts[1]].disposition is Disposition.PERMANENT
    assert outcomes[rcpts[1]].code == 550
    assert outcomes[rcpts[2]].disposition is Disposition.TRANSIENT
    assert outcomes[rcpts[2]].code == 451
    assert outcomes[rcpts[3]].disposition is Disposition.TRANSIENT
    assert outcomes[rcpts[3]].code == 452
    accepted = {r for r, o in outcomes.items() if o.disposition is Disposition.ACCEPTED}
    assert accepted == {rcpts[0], rcpts[4], rcpts[5], rcpts[6]}
    asked = Counter(a for _c, a in remote.rcpt_commands)
    assert [asked[r] for r in rcpts[1:4]] == [1, 1, 1]
    assert sorted(remote.delivered) == [rcpts[0], rcpts[4], rcpts[5], rcpts[6]]


async def test_a_later_round_can_end_in_a_permanent_refusal_for_a_recipient() -> None:
    """A recipient that got the 452 and then a 550 in its own round is failed for good, once."""
    rcpts = _rcpts(3)
    remote = _Remote(per_transaction=1, later_answers={rcpts[1]: "550 5.1.1 no such user"})
    async with _serve(remote) as port:
        outcomes = await _direct(port)(SENDER, rcpts, _message())
    assert outcomes is not None
    assert outcomes[rcpts[0]].disposition is Disposition.ACCEPTED
    assert outcomes[rcpts[1]].disposition is Disposition.PERMANENT
    assert outcomes[rcpts[2]].disposition is Disposition.ACCEPTED
    assert sorted(remote.delivered) == [rcpts[0], rcpts[2]]


async def test_the_domains_of_one_message_each_get_their_own_connection_and_rounds() -> None:
    """Recipients of two domains are two batches (two connections); the 452 of one batch's
    recipients never touches the other's, and a domain with one recipient has no round."""
    remote = _Remote(per_transaction=1)
    many = _rcpts(4, "big.example.net")
    one = ["solo@small.example.org"]
    async with _serve(remote) as port:
        outcomes = await _direct(port)(SENDER, [many[0], one[0], *many[1:]], _message())
    assert _count(outcomes, Disposition.ACCEPTED) == 5
    assert remote.connections == 2
    assert sorted(remote.delivered) == sorted(many + one)
    by_connection = Counter(t.connection for t in remote.transactions)
    assert sorted(by_connection.values()) == [1, 4]


# --------------------------------------------------------------------------- #
# Through the real relay worker: the queue row afterwards
# --------------------------------------------------------------------------- #


@pytest.fixture
def factory(tmp_path: Path) -> Iterator[sessionmaker[Session]]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'relay.db'}")
    init_schema(engine)
    session_factory = create_session_factory(engine)
    with session_scope(session_factory) as session:
        create_user(session, SENDER, "pw")
    try:
        yield session_factory
    finally:
        engine.dispose()


def _queue(factory: sessionmaker[Session], rcpts: list[str], mime: bytes) -> int:
    with session_scope(factory) as session:
        mailbox = session.scalar(
            select(Mailbox).join(Mailbox.owner).where(User.primary_address == SENDER)
        )
        assert mailbox is not None
        row = OutboundMessage(
            mailbox_id=mailbox.id,
            envelope_from=SENDER,
            envelope_to=json.dumps(rcpts),
            mime_blob=mime,
            state=OutboundState.QUEUED,
            next_attempt_at=datetime.now(UTC),
            recipient_status=None,
        )
        session.add(row)
        session.flush()
        return row.id


def _status(
    factory: sessionmaker[Session], row_id: int
) -> tuple[OutboundState, int, dict[str, Any]]:
    with session_scope(factory) as session:
        row = session.get(OutboundMessage, row_id)
        assert row is not None
        return row.state, row.attempts, json.loads(row.recipient_status or "{}")


@pytest.mark.parametrize("size", [0, 1_200_000], ids=["whole", "streamed"])
async def test_the_relay_worker_settles_the_row_in_one_pass(
    factory: sessionmaker[Session], size: int
) -> None:
    """Six recipients at one 452-ing tenant: one pass of the real worker delivers them all, the
    row is SENT after one attempt with every recipient "sent" (the production case took an hour,
    one recipient per retry). A message of a megabyte or more goes through the relay in pieces."""
    remote = _Remote(per_transaction=1)
    mime = _message(size)
    rcpts = _rcpts(6)
    row_id = _queue(factory, rcpts, mime)
    async with _serve(remote) as port:
        relay = OutboundRelay(factory, _direct(port))
        assert await relay.process_once() == 1
    state, attempts, status = _status(factory, row_id)
    assert state == OutboundState.SENT
    assert attempts == 1
    assert {r: s["state"] for r, s in status.items()} == dict.fromkeys(rcpts, "sent")
    assert sorted(remote.delivered) == rcpts
    assert remote.connections == 1
    _assert_whole_message_each_time(remote, mime)


async def test_the_relay_worker_retries_only_what_the_rounds_left(
    factory: sessionmaker[Session],
) -> None:
    """The server takes one recipient per connection in all: the pass delivers one, the row stays
    queued with five pending, and the next pass (backoff collapsed) sends to the five only, never
    to the one already delivered."""
    remote = _Remote(per_transaction=1, per_connection=1)
    mime = _message()
    rcpts = _rcpts(6)
    row_id = _queue(factory, rcpts, mime)
    async with _serve(remote) as port:
        relay = OutboundRelay(factory, _direct(port))
        assert await relay.process_once() == 0
        state, attempts, status = _status(factory, row_id)
        assert state == OutboundState.QUEUED and attempts == 1
        assert Counter(s["state"] for s in status.values()) == {"sent": 1, "pending": 5}
        with session_scope(factory) as session:
            for row in session.scalars(select(OutboundMessage)):
                row.next_attempt_at = datetime.now(UTC)
        await relay.process_once()
    _state, _attempts, status = _status(factory, row_id)
    assert Counter(s["state"] for s in status.values()) == {"sent": 2, "pending": 4}
    assert len(remote.delivered) == len(set(remote.delivered)) == 2
    first, second = (t.rcpts for t in remote.transactions)
    assert first == [rcpts[0]] and second == [rcpts[1]]


async def test_the_relay_worker_with_a_dropped_connection_keeps_the_delivered_ones(
    factory: sessionmaker[Session],
) -> None:
    remote = _Remote(per_transaction=1, drop_after=2)
    rcpts = _rcpts(6)
    row_id = _queue(factory, rcpts, _message())
    async with _serve(remote) as port:
        relay = OutboundRelay(factory, _direct(port))
        assert await relay.process_once() == 0
    state, _attempts, status = _status(factory, row_id)
    assert state == OutboundState.QUEUED
    assert Counter(s["state"] for s in status.values()) == {"sent": 2, "pending": 4}
    assert {r for r, s in status.items() if s["state"] == "sent"} == set(remote.delivered)
