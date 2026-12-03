"""Greylisting -- the inbound MX honours rspamd's request to defer.

Everything runs against ``tests/support/fake_rspamd.py``; no test reaches a real rspamd or does DNS.
The clients are global addresses (TEST-NET ranges are not global, so the default ``PEER`` of
``test_rspamd.py`` would be exempt by design -- see ``test_a_non_global_client_is_never_deferred``).
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from typing import Any

import aiosmtplib
import pytest
import pytest_asyncio
from aiosmtpd.smtp import SMTP, Envelope
from aiosmtpd.smtp import Session as SmtpSession
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from fake_rspamd import FakeRspamd
from pyexchangeserver.config import Config
from pyexchangeserver.rspamd import DEFAULT_DEFER_MESSAGE, SpamVerdict, parse_verdict
from pyexchangeserver.smtp import greylist as greylist_module
from pyexchangeserver.smtp import inbound as inbound_module
from pyexchangeserver.smtp.greylist import (
    DeferralLedger,
    Greylister,
    greylistable_peer,
    is_correspondent,
    reply_text,
    triplet_key,
)
from pyexchangeserver.smtp.inbound import InboundHandler
from pyexchangeserver.store import (
    Item,
    Mailbox,
    OutboundMessage,
    Recipient,
    RecipientType,
    SpecialFolder,
    create_user,
    session_scope,
    user_by_address,
)
from pyexchangeserver.store.service import folder_by_role

#: A global address (example.com's), so the client can be deferred.
GLOBAL_PEER = ("93.184.216.34", 4242)
HELO = "mail.sender.example"


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest_asyncio.fixture
async def fake() -> AsyncIterator[FakeRspamd]:
    async with FakeRspamd() as server:
        yield server


@pytest.fixture(autouse=True)
def no_real_dns(monkeypatch: pytest.MonkeyPatch) -> None:
    async def unresolved(_ip: str, **_kw: Any) -> str | None:
        return None

    monkeypatch.setattr(inbound_module, "forward_confirmed_rdns", unresolved)


@pytest.fixture
def users(factory: sessionmaker[Session]) -> sessionmaker[Session]:
    with session_scope(factory) as session:
        for address in ("bob@example.com", "carol@example.com", "alice@example.com"):
            create_user(session, address, "pw")
    return factory


def _config(fake: FakeRspamd, **overrides: Any) -> Config:
    settings: dict[str, Any] = {
        "helo_name": "mx.example.net",
        "rspamd_timeout": 2.0,
        "rspamd_url": fake.url,
        "rspamd_controller_url": fake.url,
    }
    settings.update(overrides)
    return Config(**settings)


def _message(
    subject: str = "Hello",
    *,
    to: str = "bob@example.com",
    sender: str = "sender@sender.example",
    body: str = "hello there",
) -> bytes:
    return (f"From: {sender}\r\nTo: {to}\r\nSubject: {subject}\r\n\r\n{body}\r\n").encode()


def _session(peer: tuple[str, int] = GLOBAL_PEER, auth: str | None = None) -> SmtpSession:
    session = SmtpSession(asyncio.get_running_loop())
    session.peer = peer  # ty: ignore[invalid-assignment]
    session.host_name = HELO
    if auth is not None:
        session.auth_data = auth
    return session


async def _send(
    handler: InboundHandler,
    content: bytes,
    *,
    rcpts: tuple[str, ...] = ("bob@example.com",),
    mail_from: str | None = "sender@sender.example",
    session: SmtpSession | None = None,
) -> str:
    envelope = Envelope()
    envelope.mail_from = mail_from
    envelope.rcpt_tos = list(rcpts)
    envelope.content = content
    return await handler.handle_DATA(None, session or _session(), envelope)


def _count(factory: sessionmaker[Session], role: SpecialFolder, address: str = "bob@example.com"):
    with session_scope(factory) as session:
        user = user_by_address(session, address)
        assert user is not None
        mailbox = session.scalar(select(Mailbox).where(Mailbox.owner_user_id == user.id))
        assert mailbox is not None
        folder = folder_by_role(session, mailbox.id, role)
        assert folder is not None
        return len(session.scalars(select(Item).where(Item.folder_id == folder.id)).all())


def _nothing_queued(factory: sessionmaker[Session]) -> bool:
    with session_scope(factory) as session:
        return session.scalars(select(OutboundMessage)).all() == []


def _infos(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.levelno == logging.INFO]


# --------------------------------------------------------------------------- #
# The verdict carries rspamd's SMTP text
# --------------------------------------------------------------------------- #


def test_the_verdict_carries_rspamds_smtp_message() -> None:
    verdict = parse_verdict(
        {"action": "soft reject", "score": 4.5, "messages": {"smtp_message": "Try again later"}}
    )
    assert verdict.deferred and verdict.message == "Try again later"
    assert parse_verdict({"action": "soft reject", "score": 1.0}).message is None


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Try again later\r\nX-Injected: 1", "Try again later X-Injected: 1"),
        ("  spaced   out \t text ", "spaced out text"),
        ("café ok", "caf ok"),
        ("\x00\x07\x7f", None),
        ("", None),
        (42, None),
        ("x" * 500, "x" * 120),
    ],
)
def test_the_smtp_message_is_reduced_to_one_printable_ascii_line(
    raw: object, expected: str | None
) -> None:
    verdict = parse_verdict(
        {"action": "soft reject", "score": 1.0, "messages": {"smtp_message": raw}}
    )
    assert verdict.message == expected
    if verdict.message:
        assert verdict.message.isprintable() and "\n" not in verdict.message


def test_a_messages_value_that_is_not_an_object_is_no_message() -> None:
    assert parse_verdict({"action": "soft reject", "score": 1, "messages": "x"}).message is None


def test_reply_text_uses_rspamds_message_or_the_default() -> None:
    assert reply_text("Try again later") == "451 4.7.1 Try again later"
    assert reply_text(None) == f"451 4.7.1 {DEFAULT_DEFER_MESSAGE}"


# --------------------------------------------------------------------------- #
# Config
# --------------------------------------------------------------------------- #


def test_config_defaults_greylisting_on(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("GREYLIST", "GREYLIST_MIN_WAIT"):
        monkeypatch.delenv(f"PYEXCHANGE_{name}", raising=False)
    config = Config.from_env()
    assert config.greylist_enabled is True and config.greylist_min_wait == 300.0
    assert config.hardening_invalid == ()


def test_config_reads_the_kill_switch_and_the_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PYEXCHANGE_GREYLIST", "0")
    monkeypatch.setenv("PYEXCHANGE_GREYLIST_MIN_WAIT", "90")
    config = Config.from_env()
    assert config.greylist_enabled is False and config.greylist_min_wait == 90.0


@pytest.mark.parametrize(
    ("name", "value"),
    [("GREYLIST", "maybe"), ("GREYLIST_MIN_WAIT", "-5"), ("GREYLIST_MIN_WAIT", "x")],
)
def test_config_invalid_values_fall_back_and_are_named(
    monkeypatch: pytest.MonkeyPatch, name: str, value: str
) -> None:
    monkeypatch.setenv(f"PYEXCHANGE_{name}", value)
    config = Config.from_env()
    assert config.greylist_enabled is True and config.greylist_min_wait == 300.0
    assert name in config.hardening_invalid


# --------------------------------------------------------------------------- #
# The ledger and the peer test
# --------------------------------------------------------------------------- #


def test_ledger_defers_until_min_wait_then_accepts_once() -> None:
    clock = Clock()
    ledger = DeferralLedger(min_wait=300, clock=clock)
    assert ledger.attempt("k") == (True, 0.0)  # first sight starts the clock
    clock.advance(299)
    assert ledger.attempt("k") == (True, 299.0)  # rspamd and we agree: still too early
    clock.advance(1)
    assert ledger.attempt("k") == (False, 300.0)  # a real retry
    assert ledger.attempt("k") == (True, 0.0)  # forgotten after the acceptance
    assert ledger.attempt("other") == (True, 0.0)  # another message has its own clock


def test_ledger_forgets_a_message_that_never_came_back_and_stays_bounded() -> None:
    clock = Clock()
    ledger = DeferralLedger(min_wait=300, ttl=1000, max_entries=3, clock=clock)
    ledger.attempt("old")
    clock.advance(1001)
    assert ledger.attempt("old") == (True, 0.0)  # expired: counted as new, not as a retry
    for key in ("a", "b", "c", "d"):
        ledger.attempt(key)
    assert len(ledger) == 3  # the oldest were dropped


def test_triplet_key_ignores_recipient_order_case_and_the_client() -> None:
    one = triplet_key("A@x.example", ["b@example.com", "C@example.com"], "dig")
    assert one == triplet_key("a@x.example", ["c@example.com", "B@example.com"], "dig")
    assert one != triplet_key("a@x.example", ["c@example.com", "b@example.com"], "other")
    assert one != triplet_key("z@x.example", ["c@example.com", "b@example.com"], "dig")
    assert one != triplet_key("a@x.example", ["b@example.com"], "dig")


@pytest.mark.parametrize(
    ("ip", "expected"),
    [
        ("93.184.216.34", True),
        ("2606:2800:220:1:248:1893:25c8:1946", True),
        ("::ffff:93.184.216.34", True),
        ("127.0.0.1", False),
        ("::1", False),
        ("10.1.2.3", False),
        ("192.168.5.14", False),
        ("fe80::1", False),
        ("203.0.113.9", False),  # documentation range
        ("not an address", False),
        ("", False),
        (None, False),
    ],
)
def test_only_a_global_client_can_be_deferred(ip: str | None, expected: bool) -> None:
    assert greylistable_peer(ip) is expected


# --------------------------------------------------------------------------- #
# Inbound SMTP: the deferral
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("action", ["soft reject", "greylist"])
async def test_a_deferring_verdict_is_451_at_end_of_data_and_nothing_is_stored(
    users: sessionmaker[Session],
    fake: FakeRspamd,
    caplog: pytest.LogCaptureFixture,
    action: str,
) -> None:
    fake.default = (action, 4.5)
    fake.message = "Try again later"
    handler = InboundHandler(users, config=_config(fake))
    with caplog.at_level(logging.INFO):
        reply = await _send(
            handler,
            _message("TOPSECRET-SUBJECT", body="TOPSECRET-BODY"),
            rcpts=("bob@example.com", "carol@example.com"),
        )
    assert reply == "451 4.7.1 Try again later"
    for address in ("bob@example.com", "carol@example.com"):
        assert _count(users, SpecialFolder.INBOX, address) == 0
        assert _count(users, SpecialFolder.JUNK, address) == 0
    assert _nothing_queued(users)
    lines = [m for m in _infos(caplog) if "deferred (greylist" in m]
    assert len(lines) == 1  # exactly one line per deferral ...
    assert "TOPSECRET" not in caplog.text  # ... and never any content
    assert "from='sender@sender.example'" in lines[0] and "rcpts=2" in lines[0]


async def test_the_reply_uses_rspamds_message_and_defaults_when_there_is_none(
    users: sessionmaker[Session], fake: FakeRspamd
) -> None:
    fake.default = ("soft reject", 5.0)
    handler = InboundHandler(users, config=_config(fake))
    assert await _send(handler, _message("one")) == f"451 4.7.1 {DEFAULT_DEFER_MESSAGE}"
    fake.message = "Greylisted, come back in five minutes"
    assert (
        await _send(handler, _message("two")) == "451 4.7.1 Greylisted, come back in five minutes"
    )


async def test_rspamd_is_asked_what_it_needs_to_recognise_the_retry(
    users: sessionmaker[Session], fake: FakeRspamd
) -> None:
    """The records rspamd keeps are keyed on the envelope sender, the envelope recipients, the
    client address and the message body/Subject: all of it is in the request, on every attempt."""
    fake.default = ("soft reject", 5.0)
    handler = InboundHandler(users, config=_config(fake))
    content = _message("Offer")
    await _send(handler, content, rcpts=("bob@example.com", "carol@example.com"))
    await _send(handler, content, rcpts=("bob@example.com", "carol@example.com"))
    first, second = fake.checks
    for request in (first, second):
        assert request.headers["IP"] == "93.184.216.34"
        assert request.headers["From"] == "sender@sender.example"
        assert request.headers.getall("Rcpt") == ["bob@example.com", "carol@example.com"]
        assert request.body == content  # byte-identical on every attempt
    assert first.headers["Queue-Id"] != second.headers["Queue-Id"]  # rspamd does not key on it


async def test_a_retry_rspamd_no_longer_defers_is_delivered(
    users: sessionmaker[Session], fake: FakeRspamd
) -> None:
    handler = InboundHandler(users, config=_config(fake))
    fake.default = ("soft reject", 5.0)
    assert (await _send(handler, _message("Retry"))).startswith("451 4.7.1")
    assert _count(users, SpecialFolder.INBOX) == 0
    fake.default = ("no action", 1.0)  # rspamd's record matured: the retry passes
    assert (await _send(handler, _message("Retry"))).startswith("250")
    assert _count(users, SpecialFolder.INBOX) == 1


async def test_a_retry_is_accepted_after_min_wait_even_if_rspamd_still_defers(
    users: sessionmaker[Session], fake: FakeRspamd, caplog: pytest.LogCaptureFixture
) -> None:
    """rspamd's Redis down, or a retry from a network it has no record for: the sender must not
    be deferred for ever. The same message is accepted `min_wait` after the first deferral."""
    clock = Clock()
    handler = InboundHandler(users, config=_config(fake))
    handler._greylister = Greylister(users, min_wait=300, clock=clock)
    fake.default = ("greylist", 5.0)
    content = _message("Persistent")
    assert (await _send(handler, content)).startswith("451")
    clock.advance(120)
    assert (await _send(handler, content)).startswith("451")  # too early: deferred again
    clock.advance(181)
    with caplog.at_level(logging.INFO):
        assert (await _send(handler, content)).startswith("250")  # >= 300 s after the first
    assert _count(users, SpecialFolder.INBOX) == 1
    assert any("retry accepted after 301s" in m for m in _infos(caplog))
    # A different message from the same sender is a new one, and waits its own turn.
    assert (await _send(handler, _message("Another"))).startswith("451")


async def test_a_retry_from_another_network_is_the_same_message(
    users: sessionmaker[Session], fake: FakeRspamd
) -> None:
    """The ledger is keyed on the message, not the client: a sender whose retries leave from a
    different network each time is still let through."""
    clock = Clock()
    handler = InboundHandler(users, config=_config(fake))
    handler._greylister = Greylister(users, min_wait=300, clock=clock)
    fake.default = ("soft reject", 5.0)
    content = _message("Rotating")
    assert (await _send(handler, content, session=_session(("93.184.216.34", 1)))).startswith("451")
    clock.advance(400)
    assert (await _send(handler, content, session=_session(("8.8.4.4", 1)))).startswith("250")


async def test_the_recipients_in_any_order_are_one_message(
    users: sessionmaker[Session], fake: FakeRspamd
) -> None:
    clock = Clock()
    handler = InboundHandler(users, config=_config(fake))
    handler._greylister = Greylister(users, min_wait=300, clock=clock)
    fake.default = ("soft reject", 5.0)
    content = _message("Two rcpts")
    assert (
        await _send(handler, content, rcpts=("bob@example.com", "carol@example.com"))
    ).startswith("451")
    clock.advance(301)
    assert (
        await _send(handler, content, rcpts=("carol@example.com", "bob@example.com"))
    ).startswith("250")
    assert _count(users, SpecialFolder.INBOX, "bob@example.com") == 1
    assert _count(users, SpecialFolder.INBOX, "carol@example.com") == 1


async def test_junk_and_reject_verdicts_are_not_deferrals(
    users: sessionmaker[Session], fake: FakeRspamd
) -> None:
    handler = InboundHandler(users, config=_config(fake))
    fake.default = ("add header", 7.0)
    assert (await _send(handler, _message("Spam"))).startswith("250")
    assert _count(users, SpecialFolder.JUNK) == 1
    fake.default = ("reject", 30.0)
    assert (await _send(handler, _message("Worse"))).startswith("550 5.7.1")
    fake.default = ("no action", 0.1)
    assert (await _send(handler, _message("Fine"))).startswith("250")


# --------------------------------------------------------------------------- #
# What is never deferred
# --------------------------------------------------------------------------- #


async def test_a_non_global_client_is_never_deferred(
    users: sessionmaker[Session], fake: FakeRspamd, caplog: pytest.LogCaptureFixture
) -> None:
    fake.default = ("soft reject", 5.0)
    handler = InboundHandler(users, config=_config(fake))
    for index, peer in enumerate(
        [("127.0.0.1", 1), ("::1", 1), ("10.0.0.7", 1), ("192.168.5.14", 1), ("203.0.113.9", 1)]
    ):
        with caplog.at_level(logging.INFO):
            reply = await _send(handler, _message(f"Local {index}"), session=_session(peer))
        assert reply.startswith("250"), peer
    assert _count(users, SpecialFolder.INBOX) == 5
    assert any("client is not a global address" in m for m in _infos(caplog))


async def test_the_null_sender_is_never_deferred(
    users: sessionmaker[Session], fake: FakeRspamd
) -> None:
    """A bounce or auto-reply about mail one of our users sent: they are waiting for it."""
    fake.default = ("soft reject", 5.0)
    handler = InboundHandler(users, config=_config(fake))
    for index, null in enumerate(("<>", "")):
        reply = await _send(
            handler,
            _message(f"Undelivered {index}", sender="MAILER-DAEMON@x.example"),
            mail_from=null,
        )
        assert reply.startswith("250"), null
    assert _count(users, SpecialFolder.INBOX) == 2


async def test_an_srs_return_path_is_never_deferred(
    users: sessionmaker[Session], fake: FakeRspamd
) -> None:
    """The bounce of a message we forwarded must reach the original sender through us."""
    from pyexchangeserver.smtp.srs import srs_forward

    secret = "srs-test-secret"
    wrapped = srs_forward("orig@ext.example", "example.com", secret)
    recipient = f"{wrapped.split('@', 1)[0]}@example.com"
    fake.default = ("soft reject", 5.0)
    handler = InboundHandler(
        users, config=_config(fake, srs_secret=secret, srs_domain="example.com")
    )
    # a bounce has the null sender
    reply = await _send(handler, _message("Bounce", to=recipient), rcpts=(recipient,), mail_from="")
    assert reply.startswith("250")
    with session_scope(users) as session:
        assert len(session.scalars(select(OutboundMessage)).all()) == 1  # relayed, not deferred


async def test_an_srs_return_path_exempts_no_sender_but_the_null_one(
    users: sessionmaker[Session], fake: FakeRspamd
) -> None:
    """The exemption was for a bounce of mail we forwarded, but it was granted to
    anyone who named an SRS recipient, so naming one skipped greylisting. Only the null sender is
    exempt (the test above); a sender with an address is greylisted like any other."""
    from pyexchangeserver.smtp.srs import srs_forward

    secret = "srs-test-secret"
    wrapped = srs_forward("orig@ext.example", "example.com", secret)
    recipient = f"{wrapped.split('@', 1)[0]}@example.com"
    fake.default = ("soft reject", 5.0)
    handler = InboundHandler(
        users, config=_config(fake, srs_secret=secret, srs_domain="example.com")
    )
    reply = await _send(handler, _message("Not a bounce", to=recipient), rcpts=(recipient,))
    assert reply.startswith("451 4.7.1")
    with session_scope(users) as session:
        assert session.scalars(select(OutboundMessage)).all() == []  # deferred, nothing relayed


async def test_authenticated_submission_is_never_deferred_nor_even_scored(
    users: sessionmaker[Session], fake: FakeRspamd
) -> None:
    fake.default = ("soft reject", 5.0)
    handler = InboundHandler(users, config=_config(fake))
    reply = await _send(
        handler,
        _message("Mine", sender="alice@example.com"),
        mail_from="alice@example.com",
        session=_session(auth="alice@example.com"),
    )
    assert reply == "250 Message accepted for delivery"
    assert fake.requests == []


def _write_to(factory: sessionmaker[Session], owner: str, correspondent: str) -> None:
    """``owner`` has sent a message to ``correspondent`` (an item with a recipient in Sent)."""
    with session_scope(factory) as session:
        user = user_by_address(session, owner)
        assert user is not None and user.mailbox is not None
        sent = folder_by_role(session, user.mailbox.id, SpecialFolder.SENT)
        assert sent is not None
        item = Item(
            mailbox_id=user.mailbox.id,
            folder_id=sent.id,
            mid=9001,
            added_to_folder_cn=9001,
            change_number=9001,
            subject="earlier",
        )
        session.add(item)
        session.flush()
        session.add(
            Recipient(
                item_id=item.id,
                recipient_type=RecipientType.TO,
                email_address=correspondent,
            )
        )


async def test_a_correspondent_is_never_deferred(
    users: sessionmaker[Session], fake: FakeRspamd, caplog: pytest.LogCaptureFixture
) -> None:
    _write_to(users, "bob@example.com", "Friend@Sender.Example")
    fake.default = ("soft reject", 5.0)
    handler = InboundHandler(users, config=_config(fake))
    with caplog.at_level(logging.INFO):
        reply = await _send(
            handler,
            _message("Hi", sender="friend@sender.example"),
            mail_from="friend@sender.example",
        )
    assert reply.startswith("250")
    assert any("known correspondent" in m for m in _infos(caplog))
    # ... only for the mailbox that wrote: carol never did, so mail to carol alone is deferred.
    assert (
        await _send(
            handler,
            _message("Hi", to="carol@example.com", sender="friend@sender.example"),
            rcpts=("carol@example.com",),
            mail_from="friend@sender.example",
        )
    ).startswith("451")


async def test_a_correspondent_is_found_by_the_header_from_too(
    users: sessionmaker[Session], fake: FakeRspamd
) -> None:
    """A mailing-list style envelope (VERP bounce address) with the person in the From header."""
    _write_to(users, "bob@example.com", "friend@sender.example")
    fake.default = ("soft reject", 5.0)
    handler = InboundHandler(users, config=_config(fake))
    reply = await _send(
        handler,
        _message("Hi", sender="Friend <friend@sender.example>"),
        mail_from="bounce+123@lists.sender.example",
    )
    assert reply.startswith("250")


def test_is_correspondent_looks_only_at_sent_recipients(users: sessionmaker[Session]) -> None:
    assert not is_correspondent(users, ["bob@example.com"], ["friend@sender.example"])
    # an item in the Inbox naming the address as a recipient is not "written to"
    with session_scope(users) as session:
        user = user_by_address(session, "bob@example.com")
        assert user is not None and user.mailbox is not None
        inbox = folder_by_role(session, user.mailbox.id, SpecialFolder.INBOX)
        assert inbox is not None
        item = Item(
            mailbox_id=user.mailbox.id,
            folder_id=inbox.id,
            mid=9002,
            added_to_folder_cn=9002,
            change_number=9002,
        )
        session.add(item)
        session.flush()
        session.add(
            Recipient(
                item_id=item.id,
                recipient_type=RecipientType.TO,
                email_address="friend@sender.example",
            )
        )
    assert not is_correspondent(users, ["bob@example.com"], ["friend@sender.example"])
    _write_to(users, "bob@example.com", "friend@sender.example")
    assert is_correspondent(users, ["bob@example.com"], ["friend@sender.example"])
    assert is_correspondent(
        users, ["nobody@example.com", "bob@example.com"], ["x@y.example", "FRIEND@sender.example"]
    )
    assert not is_correspondent(users, ["carol@example.com"], ["friend@sender.example"])
    assert not is_correspondent(users, ["bob@example.com"], [])


# --------------------------------------------------------------------------- #
# The kill switch and the fail-open rule
# --------------------------------------------------------------------------- #


async def test_the_kill_switch_delivers_as_before(
    users: sessionmaker[Session], fake: FakeRspamd, caplog: pytest.LogCaptureFixture
) -> None:
    fake.default = ("soft reject", 5.0)
    handler = InboundHandler(users, config=_config(fake, greylist_enabled=False))
    with caplog.at_level(logging.INFO):
        assert (await _send(handler, _message("Off"))).startswith("250")
    assert _count(users, SpecialFolder.INBOX) == 1
    assert any("greylisting is off" in m for m in _infos(caplog))


@pytest.mark.parametrize("failure", ["timeout", "bad-json", "http-500", "unknown-action"])
async def test_an_unusable_rspamd_never_defers_even_a_global_client(
    users: sessionmaker[Session], fake: FakeRspamd, failure: str
) -> None:
    config = _config(fake, rspamd_timeout=0.2)
    if failure == "timeout":
        fake.delay = 1.0
    elif failure == "bad-json":
        fake.raw = b"\x00 not json"
    elif failure == "http-500":
        fake.raw, fake.status = b"{}", 500
    else:
        fake.raw = b'{"action": "teleport", "score": 1}'
    handler = InboundHandler(users, config=config)
    assert (await _send(handler, _message("Still arrives"))).startswith("250")
    assert _count(users, SpecialFolder.INBOX) == 1


async def test_without_rspamd_nothing_is_ever_deferred(users: sessionmaker[Session]) -> None:
    handler = InboundHandler(users, config=Config(helo_name="mx.example.net"))
    assert (await _send(handler, _message("Plain"))).startswith("250")


# --------------------------------------------------------------------------- #
# On the wire
# --------------------------------------------------------------------------- #


async def test_a_real_sender_sees_451_after_dot_and_the_retry_gets_250(
    users: sessionmaker[Session], fake: FakeRspamd, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Through aiosmtpd and an SMTP client: the 451 arrives as the reply to the end of DATA, the
    message is not stored, and the same message sent again once rspamd lets it through is."""
    monkeypatch.setattr(greylist_module, "greylistable_peer", lambda ip: True)
    handler = InboundHandler(users, config=_config(fake))
    loop = asyncio.get_running_loop()
    server = await loop.create_server(lambda: SMTP(handler), host="127.0.0.1", port=0)
    port = server.sockets[0].getsockname()[1]
    content = _message("Over the wire")
    try:
        fake.default = ("soft reject", 5.0)
        async with aiosmtplib.SMTP(hostname="127.0.0.1", port=port) as client:
            await client.ehlo()
            await client.mail("sender@sender.example")
            await client.rcpt("bob@example.com")
            with pytest.raises(aiosmtplib.SMTPDataError) as refused:
                await client.data(content)
        assert refused.value.code == 451 and "4.7.1" in refused.value.message
        assert _count(users, SpecialFolder.INBOX) == 0
        fake.default = ("no action", 0.2)
        async with aiosmtplib.SMTP(hostname="127.0.0.1", port=port) as client:
            await client.ehlo()
            await client.mail("sender@sender.example")
            await client.rcpt("bob@example.com")
            reply = await client.data(content)
            assert reply.code == 250
    finally:
        server.close()
        await server.wait_closed()
    assert _count(users, SpecialFolder.INBOX) == 1


def test_spam_verdict_equality_is_unchanged_by_the_message_field() -> None:
    assert SpamVerdict("add header", 7.4, 15.0) == parse_verdict(
        {"action": "add header", "score": 7.4, "required_score": 15.0}
    )


def test_startup_warns_about_an_invalid_hardening_value(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from pyexchangeserver.__main__ import _configure_logging

    monkeypatch.setenv("PYEXCHANGE_GREYLIST", "perhaps")
    monkeypatch.setenv("PYEXCHANGE_GREYLIST_MIN_WAIT", "soon")
    project = logging.getLogger("pyexchangeserver")
    saved = project.level  # _configure_logging sets it; other tests count INFO records
    try:
        with caplog.at_level(logging.WARNING):
            _configure_logging(Config.from_env())
    finally:
        project.setLevel(saved)
    assert "PYEXCHANGE_GREYLIST_MIN_WAIT" in caplog.text
    assert "PYEXCHANGE_GREYLIST," in caplog.text or "PYEXCHANGE_GREYLIST;" in caplog.text


def test_the_shipped_rspamd_files_are_what_the_docs_say() -> None:
    """``deployment/rspamd/local.d`` (verified against rspamd 4.2.0): a 30-day expiry and a plain
    list of provider domains, one per line, comments allowed."""
    import re
    from pathlib import Path

    folder = Path(__file__).resolve().parents[2] / "deployment" / "rspamd" / "local.d"
    conf = [
        line.strip()
        for line in (folder / "greylist.conf").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
    assert conf == ["expire = 30d;"]
    domains = [
        line.strip()
        for line in (folder / "greylist-whitelist-domains.inc")
        .read_text(encoding="utf-8")
        .splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
    assert {"google.com", "outlook.com", "yahoo.com", "amazonses.com"} <= set(domains)
    assert all(re.fullmatch(r"[a-z0-9][a-z0-9.-]*\.[a-z]{2,}", d) for d in domains), domains
    assert len(domains) == len(set(domains))
