"""rspamd content spam filtering: config, client, SMTP integration.

Everything runs against ``tests/support/fake_rspamd.py`` (an in-process aiohttp server speaking
rspamd's
``/checkv2`` and controller endpoints); no test reaches a real rspamd or does real DNS. The
learning paths through EAS / EWS are the scenario
``tests/device/scenarios/test_junk_learning.py``;
the inbound-spam-lands-in-Junk-on-both-devices scenario is ``test_spam_in_junk.py``.
"""

from __future__ import annotations

import asyncio
import logging
import socket
from collections.abc import AsyncIterator
from typing import Any

import dns.resolver
import dns.reversename
import pytest
import pytest_asyncio
from aiosmtpd.smtp import Envelope
from aiosmtpd.smtp import Session as SmtpSession
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from fake_rspamd import FakeRspamd
from pyexchangeserver import rspamd as rspamd_module
from pyexchangeserver.__main__ import _configure_logging
from pyexchangeserver.config import Config
from pyexchangeserver.content.headers import strip_header_fields
from pyexchangeserver.rspamd import (
    LEARN_MAX_BYTES,
    LEARN_MAX_EVENTS,
    LearnQueue,
    RspamdClient,
    SpamVerdict,
    controller_url_for,
    forward_confirmed_rdns,
    parse_verdict,
    spam_headers,
    stamp_spam_headers,
)
from pyexchangeserver.smtp import inbound as inbound_module
from pyexchangeserver.smtp.inbound import InboundHandler
from pyexchangeserver.store import (
    Item,
    Mailbox,
    OutboundMessage,
    SpecialFolder,
    create_user,
    session_scope,
    user_by_address,
)
from pyexchangeserver.store.service import folder_by_role

PEER = ("203.0.113.9", 4242)
HELO = "mail.sender.example"
LEARN_PASSWORD = "s3cret-learn-pw-XYZZY"


# --------------------------------------------------------------------------- #
# Fixtures and helpers
# --------------------------------------------------------------------------- #


@pytest_asyncio.fixture
async def fake() -> AsyncIterator[FakeRspamd]:
    async with FakeRspamd() as server:
        yield server


@pytest.fixture(autouse=True)
def no_real_dns(monkeypatch: pytest.MonkeyPatch) -> None:
    """The connecting client has no reverse name unless a test says so; nothing does real DNS."""

    async def unresolved(_ip: str, **_kw: Any) -> str | None:
        return None

    monkeypatch.setattr(inbound_module, "forward_confirmed_rdns", unresolved)


@pytest.fixture
def users(factory: sessionmaker[Session]) -> sessionmaker[Session]:
    with session_scope(factory) as session:
        for address in ("bob@example.com", "carol@example.com", "alice@example.com"):
            create_user(session, address, "pw")
    return factory


def _config(fake: FakeRspamd | None, **overrides: Any) -> Config:
    settings: dict[str, Any] = {"helo_name": "mx.example.net", "rspamd_timeout": 2.0}
    if fake is not None:
        settings["rspamd_url"] = settings["rspamd_controller_url"] = fake.url
    settings.update(overrides)
    return Config(**settings)


def _message(
    subject: str = "Hello",
    *,
    extra: str = "",
    to: str = "bob@example.com",
    sender: str = "sender@sender.example",
    body: str = "hello there",
) -> bytes:
    return (f"{extra}From: {sender}\r\nTo: {to}\r\nSubject: {subject}\r\n\r\n{body}\r\n").encode()


def _smtp_session(peer: tuple[str, int] = PEER, auth: str | None = None) -> SmtpSession:
    session = SmtpSession(asyncio.get_running_loop())
    # aiosmtpd types `peer` as str but fills it from `get_extra_info("peername")`: a tuple.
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
    return await handler.handle_DATA(None, session or _smtp_session(), envelope)


def _stored(
    factory: sessionmaker[Session], role: SpecialFolder, address: str = "bob@example.com"
) -> list[bytes]:
    with session_scope(factory) as session:
        user = user_by_address(session, address)
        assert user is not None
        mailbox = session.scalar(select(Mailbox).where(Mailbox.owner_user_id == user.id))
        assert mailbox is not None
        folder = folder_by_role(session, mailbox.id, role)
        assert folder is not None
        rows = session.scalars(
            select(Item).where(Item.folder_id == folder.id).order_by(Item.id)
        ).all()
        return [_without_return_path(bytes(row.mime_blob or b"")) for row in rows]


def _without_return_path(blob: bytes) -> bytes:
    """``blob`` less the ``Return-Path`` line the final-delivery server writes on top of every
    delivered message (RFC 5321 section 4.4): what these tests pin is what the content
    filter and the inbound-auth stamp do to the message, not that header."""
    if blob.startswith(b"Return-Path: <"):
        return blob.split(b"\r\n", 1)[1]
    return blob


def _headers_of(blob: bytes) -> list[str]:
    head = blob.split(b"\r\n\r\n", 1)[0].decode()
    return [line for line in head.split("\r\n") if line and line[0] not in " \t"]


# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #


def _clear_rspamd_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("URL", "TIMEOUT", "PASSWORD", "CONTROLLER_URL"):
        monkeypatch.delenv(f"PYEXCHANGE_RSPAMD_{name}", raising=False)


def test_config_default_is_off(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_rspamd_env(monkeypatch)
    config = Config.from_env()
    assert config.rspamd_url is None
    assert config.rspamd_timeout == 5.0
    assert config.rspamd_password is None
    assert config.rspamd_controller_url is None
    assert config.rspamd_invalid == ()
    assert RspamdClient.from_config(config) is None
    assert RspamdClient.from_config(None) is None


def test_config_reads_the_env(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_rspamd_env(monkeypatch)
    monkeypatch.setenv("PYEXCHANGE_RSPAMD_URL", "http://127.0.0.1:11333/")
    monkeypatch.setenv("PYEXCHANGE_RSPAMD_TIMEOUT", "2.5")
    monkeypatch.setenv("PYEXCHANGE_RSPAMD_PASSWORD", LEARN_PASSWORD)
    monkeypatch.setenv("PYEXCHANGE_RSPAMD_CONTROLLER_URL", "http://10.9.8.7:9999")
    config = Config.from_env()
    assert config.rspamd_url == "http://127.0.0.1:11333"
    assert config.rspamd_timeout == 2.5
    assert config.rspamd_password == LEARN_PASSWORD
    assert config.rspamd_controller_url == "http://10.9.8.7:9999"
    assert config.rspamd_invalid == ()
    client = RspamdClient.from_config(config)
    assert client is not None and client.controller_url == "http://10.9.8.7:9999"


@pytest.mark.parametrize(
    "url", ["rspamd", "ftp://host/", "http://", "http://u:p@host:1/", "http://h:x"]
)
def test_config_invalid_url_leaves_the_feature_off(
    monkeypatch: pytest.MonkeyPatch, url: str
) -> None:
    _clear_rspamd_env(monkeypatch)
    monkeypatch.setenv("PYEXCHANGE_RSPAMD_URL", url)
    config = Config.from_env()
    assert config.rspamd_url is None
    assert config.rspamd_invalid == ("RSPAMD_URL",)


@pytest.mark.parametrize("value", ["abc", "0", "-3", "nan", "inf", ""])
def test_config_invalid_timeout_falls_back_to_the_default(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    _clear_rspamd_env(monkeypatch)
    monkeypatch.setenv("PYEXCHANGE_RSPAMD_TIMEOUT", value)
    config = Config.from_env()
    assert config.rspamd_timeout == 5.0
    assert config.rspamd_invalid == ("RSPAMD_TIMEOUT",)


def test_config_password_is_not_in_the_repr() -> None:
    config = Config(rspamd_url="http://127.0.0.1:11333", rspamd_password=LEARN_PASSWORD)
    assert LEARN_PASSWORD not in repr(config)


def test_startup_warns_about_an_invalid_value(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _clear_rspamd_env(monkeypatch)
    monkeypatch.setenv("PYEXCHANGE_RSPAMD_URL", "not a url")
    proj = logging.getLogger("pyexchangeserver")
    saved = proj.level
    try:
        with caplog.at_level(logging.WARNING):
            _configure_logging(Config.from_env())
    finally:
        proj.setLevel(saved)
    assert any("PYEXCHANGE_RSPAMD_URL" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize(
    ("url", "controller"),
    [
        ("http://127.0.0.1:11333", "http://127.0.0.1:11334"),
        ("http://127.0.0.1:11333/", "http://127.0.0.1:11334"),
        ("https://rspamd.internal/prefix", "https://rspamd.internal:11334"),
        ("http://[::1]:11333", "http://[::1]:11334"),
    ],
)
def test_controller_url_defaults_to_port_11334_of_the_same_host(url: str, controller: str) -> None:
    assert controller_url_for(url) == controller
    assert RspamdClient(url).controller_url == controller


def test_explicit_controller_url_wins() -> None:
    client = RspamdClient("http://127.0.0.1:11333", controller_url="http://10.0.0.5:1234/")
    assert client.controller_url == "http://10.0.0.5:1234"


# --------------------------------------------------------------------------- #
# The verdict and its headers
# --------------------------------------------------------------------------- #


def test_parse_verdict_accepts_a_real_reply_shape() -> None:
    verdict = parse_verdict(
        {"is_skipped": False, "score": 7.4, "required_score": 15.0, "action": "Add Header"}
    )
    assert verdict == SpamVerdict("add header", 7.4, 15.0)
    assert verdict.junk and not verdict.reject and not verdict.deferred


@pytest.mark.parametrize(
    ("action", "junk", "reject", "deferred"),
    [
        ("no action", False, False, False),
        ("greylist", False, False, True),
        ("soft reject", False, False, True),
        ("add header", True, False, False),
        ("rewrite subject", True, False, False),
        ("quarantine", True, False, False),
        ("discard", True, False, False),
        ("reject", False, True, False),
    ],
)
def test_action_classes(action: str, junk: bool, reject: bool, deferred: bool) -> None:
    verdict = parse_verdict({"action": action, "score": 1})
    assert (verdict.junk, verdict.reject, verdict.deferred) == (junk, reject, deferred)


@pytest.mark.parametrize(
    "payload",
    [
        None,
        [],
        "no action",
        {},
        {"score": 1.0},
        {"action": "no action"},
        {"action": "no action", "score": "1.0"},
        {"action": "no action", "score": True},
        {"action": "no action", "score": float("nan")},
        {"action": "no action", "score": float("inf")},
        {"action": 3, "score": 1.0},
        {"action": "obliterate", "score": 1.0},
    ],
)
def test_parse_verdict_rejects_an_unusable_reply(payload: object) -> None:
    with pytest.raises(ValueError):
        parse_verdict(payload)


def test_spam_headers_shape() -> None:
    junk = spam_headers(SpamVerdict("add header", 7.4, 15.0))
    ham = spam_headers(SpamVerdict("no action", -0.123))
    assert junk == (
        b'X-Spam-Status: Yes, score=7.40 required=15.00 action="add header"\r\n'
        b"X-Spam-Score: 7.40\r\n"
    )
    assert ham == (b'X-Spam-Status: No, score=-0.12 action="no action"\r\nX-Spam-Score: -0.12\r\n')
    assert stamp_spam_headers(b"Subject: x\r\n\r\nbody", SpamVerdict("no action", 0.0)).endswith(
        b"\r\nSubject: x\r\n\r\nbody"
    )


# --------------------------------------------------------------------------- #
# strip_header_fields: byte-preserving, case-insensitive, folding-aware
# --------------------------------------------------------------------------- #


def test_strip_header_fields_drops_matching_headers_and_nothing_else() -> None:
    content = (
        b"X-Spam-Status: No, score=-99\r\n"
        b"Received: from a (b)\r\n"
        b"x-spam-FLAG: NO\r\n"
        b" continued line\r\n"
        b"X-Spamd-Result: default: False\r\n"
        b"X-Spammer-Note: also matches the prefix\r\n"
        b"Subject: keep\r\n"
        b"X-Other: keep too\r\n"
        b"\r\n"
        b"X-Spam-Status: this is body text and stays\r\n"
    )
    assert strip_header_fields(content, b"x-spam") == (
        b"Received: from a (b)\r\nSubject: keep\r\nX-Other: keep too\r\n\r\n"
        b"X-Spam-Status: this is body text and stays\r\n"
    )


def test_strip_header_fields_without_a_match_returns_the_same_bytes() -> None:
    content = b"Subject: x\nTo: y\n\nbody\n"  # bare-LF message
    assert strip_header_fields(content, b"x-spam") is content


def test_strip_header_fields_keeps_bare_lf_line_endings() -> None:
    assert strip_header_fields(b"X-Spam-Score: 1\nSubject: x\n\nbody\n", b"x-spam") == (
        b"Subject: x\n\nbody\n"
    )


# --------------------------------------------------------------------------- #
# Forward-confirmed reverse DNS (rspamd Hostname) -- a fake resolver, never the network
# --------------------------------------------------------------------------- #


class _Rdata:
    def __init__(self, value: str) -> None:
        self.target = _Name(value)
        self.address = value


class _Name:
    def __init__(self, value: str) -> None:
        self._value = value

    def to_text(self) -> str:
        return self._value


class _FakeResolver:
    """``zone`` maps a query text (``"9.8.8.8.in-addr.arpa."``, ``"mail.x.example"``) to answers."""

    zone: dict[str, list[str]] = {}
    queries: list[tuple[str, str]] = []
    hang = False

    def __init__(self) -> None:
        self.lifetime = 0.0

    async def resolve(self, qname: Any, rdtype: str) -> list[_Rdata]:
        text = qname if isinstance(qname, str) else qname.to_text()
        type(self).queries.append((text, rdtype))
        if type(self).hang:
            await asyncio.sleep(30)
        answers = type(self).zone.get(text)
        if answers is None:
            raise dns.resolver.NXDOMAIN()
        return [_Rdata(a) for a in answers]


@pytest.fixture
def resolver(monkeypatch: pytest.MonkeyPatch) -> type[_FakeResolver]:
    _FakeResolver.zone = {}
    _FakeResolver.queries = []
    _FakeResolver.hang = False
    monkeypatch.setattr(rspamd_module.dns.asyncresolver, "Resolver", _FakeResolver)
    return _FakeResolver


async def test_rdns_is_the_forward_confirmed_name(resolver: type[_FakeResolver]) -> None:
    resolver.zone = {
        "9.8.8.8.in-addr.arpa.": ["Mail.Sender.Example."],
        "mail.sender.example": ["8.8.8.9"],
    }
    assert await forward_confirmed_rdns("8.8.8.9") == "mail.sender.example"


async def test_rdns_skips_an_unconfirmed_ptr_for_the_next_one(
    resolver: type[_FakeResolver],
) -> None:
    resolver.zone = {
        "9.8.8.8.in-addr.arpa.": ["liar.example.", "honest.example."],
        "liar.example": ["192.0.2.1"],
        "honest.example": ["8.8.8.8", "8.8.8.9"],
    }
    assert await forward_confirmed_rdns("8.8.8.9") == "honest.example"


async def test_rdns_unconfirmed_or_missing_is_none(resolver: type[_FakeResolver]) -> None:
    resolver.zone = {"9.8.8.8.in-addr.arpa.": ["liar.example."], "liar.example": ["192.0.2.1"]}
    assert await forward_confirmed_rdns("8.8.8.9") is None
    resolver.zone = {}
    assert await forward_confirmed_rdns("8.8.8.9") is None


async def test_rdns_ignores_ptr_names_that_are_not_hostnames(
    resolver: type[_FakeResolver],
) -> None:
    resolver.zone = {"9.8.8.8.in-addr.arpa.": ["evil\\010x: y.example."]}
    assert await forward_confirmed_rdns("8.8.8.9") is None
    assert resolver.queries == [("9.8.8.8.in-addr.arpa.", "PTR")]  # never queried the name


async def test_rdns_uses_aaaa_for_ipv6(resolver: type[_FakeResolver]) -> None:
    ip = "2606:4700:4700::1111"
    resolver.zone = {
        dns.reversename.from_address(ip).to_text(): ["v6.sender.example."],
        "v6.sender.example": [ip],
    }
    assert await forward_confirmed_rdns(ip) == "v6.sender.example"
    assert ("v6.sender.example", "AAAA") in resolver.queries


@pytest.mark.parametrize("ip", ["127.0.0.1", "10.1.2.3", "192.168.0.7", "203.0.113.9", "::1", "x"])
async def test_rdns_does_not_query_for_non_global_or_invalid_addresses(
    resolver: type[_FakeResolver], ip: str
) -> None:
    assert await forward_confirmed_rdns(ip) is None
    assert resolver.queries == []


async def test_rdns_is_bounded_by_its_lifetime(resolver: type[_FakeResolver]) -> None:
    resolver.hang = True
    started = asyncio.get_running_loop().time()
    assert await forward_confirmed_rdns("8.8.8.9", lifetime=0.2) is None
    assert asyncio.get_running_loop().time() - started < 5


# --------------------------------------------------------------------------- #
# The client: what it sends, how it fails
# --------------------------------------------------------------------------- #


async def _check(client: RspamdClient, content: bytes = b"Subject: x\r\n\r\nbody\r\n", **kw: Any):  # noqa: ANN202
    args: dict[str, Any] = {
        "ip": "198.51.100.7",
        "helo": "mail.sender.example",
        "mail_from": "a@sender.example",
        "rcpts": ["bob@example.com"],
        "queue_id": "q1",
        "mta_name": "mx.example.net",
        "hostname": None,
    }
    args.update(kw)
    return await client.check(content, **args)


async def test_check_sends_the_protocol_headers_and_the_raw_message(fake: FakeRspamd) -> None:
    client = fake.client(password=LEARN_PASSWORD)
    content = b"Subject: x\r\n\r\nbody \xff\xfe 8bit\r\n"
    verdict = await _check(
        client,
        content,
        rcpts=["bob@example.com", "carol@example.com"],
        hostname="mail.sender.example",
    )
    assert verdict == SpamVerdict("no action", 0.3, 15.0)
    (request,) = fake.checks
    assert request.body == content  # exactly as received
    assert request.headers["IP"] == "198.51.100.7"
    assert request.headers["Helo"] == "mail.sender.example"
    assert request.headers["Hostname"] == "mail.sender.example"
    assert request.headers["From"] == "a@sender.example"
    assert request.headers.getall("Rcpt") == ["bob@example.com", "carol@example.com"]
    assert request.headers["Queue-Id"] == "q1"
    assert request.headers["MTA-Name"] == "mx.example.net"
    # The controller password belongs to the controller only.
    assert "Password" not in request.headers


async def test_check_omits_hostname_when_unresolved_and_marks_the_null_sender(
    fake: FakeRspamd,
) -> None:
    client = fake.client()
    await _check(client, hostname=None, mail_from="", mta_name=None, ip=None, helo=None)
    (request,) = fake.checks
    assert "Hostname" not in request.headers
    assert "MTA-Name" not in request.headers
    assert "IP" not in request.headers
    assert request.headers["From"] == "<>"


async def test_check_sanitizes_peer_supplied_header_values(fake: FakeRspamd) -> None:
    client = fake.client()
    await _check(client, helo="evil\r\nX-Injected: 1" + "x" * 1000, mail_from="a\x00b@c\r\n")
    (request,) = fake.checks
    assert "X-Injected" not in request.headers
    assert request.headers["Helo"].startswith("evilX-Injected: 1x")
    assert len(request.headers["Helo"]) == 255
    assert request.headers["From"] == "ab@c"


async def test_check_failures_fail_open_with_one_warning_naming_the_reason(
    fake: FakeRspamd, caplog: pytest.LogCaptureFixture
) -> None:
    client = fake.client(timeout=0.2)
    caplog.set_level(logging.DEBUG)
    fake.delay = 1.0
    assert await _check(client) is None
    fake.delay = 0.0
    fake.raw = b"<html>not json</html>"
    assert await _check(client) is None
    fake.raw = b'{"action": "no action", "score": 0}'
    fake.status = 503
    assert await _check(client) is None
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1  # rate limited: one line, the rest counted
    assert "timed out" in warnings[0].getMessage()
    assert "delivering without a content verdict" in warnings[0].getMessage()


async def test_check_connection_refused_fails_open(caplog: pytest.LogCaptureFixture) -> None:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    # The timeout must outlast the refusal itself: Linux refuses a closed loopback port at once,
    # but Windows retries the SYN for ~2 s before reporting it, so a 1 s budget turned the
    # refusal into a timeout on the Windows smoke runner.
    client = RspamdClient(f"http://127.0.0.1:{port}", timeout=10.0)
    with caplog.at_level(logging.WARNING):
        assert await _check(client) is None
    (warning,) = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert "connection error" in warning.getMessage()


@pytest.mark.parametrize(
    ("raw", "status", "reason"),
    [
        (b"{not json", 200, "unusable reply"),
        (b'{"action": "no action"}', 200, "unusable reply"),
        (b'{"action": "bogus", "score": 1}', 200, "unusable reply"),
        (b'{"action": "reject", "score": 99}', 500, "HTTP 500"),
        (b'{"action": "reject", "score": 99}', 403, "HTTP 403"),
    ],
)
async def test_check_unusable_replies_fail_open(
    fake: FakeRspamd,
    caplog: pytest.LogCaptureFixture,
    raw: bytes,
    status: int,
    reason: str,
) -> None:
    fake.raw, fake.status = raw, status
    with caplog.at_level(logging.WARNING):
        assert await _check(fake.client()) is None
    (warning,) = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert reason in warning.getMessage()


async def test_failure_warnings_are_rate_limited_and_counted(fake: FakeRspamd) -> None:
    clock = [1000.0]
    client = fake.client(clock=lambda: clock[0])
    fake.status = 500
    records: list[logging.LogRecord] = []

    class Capture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record)

    logger = logging.getLogger("pyexchangeserver.rspamd")
    handler = Capture(logging.WARNING)
    logger.addHandler(handler)
    try:
        for _ in range(3):
            await _check(client)
        assert len(records) == 1
        clock[0] += 61
        await _check(client)
        assert len(records) == 2
        assert "2 similar warnings suppressed" in records[1].getMessage()
        await _check(client)
        assert len(records) == 2  # the interval restarted at the second line
    finally:
        logger.removeHandler(handler)


async def test_nothing_secret_reaches_the_log(
    fake: FakeRspamd, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    client = fake.client(password=LEARN_PASSWORD)
    await _check(client, b"Subject: TOPSECRET-SUBJECT\r\n\r\nTOPSECRET-BODY\r\n")
    fake.status = 500
    await _check(client, b"Subject: TOPSECRET-SUBJECT\r\n\r\nTOPSECRET-BODY\r\n")
    fake.learn_status = 500
    await client.learn("spam", b"Subject: TOPSECRET-SUBJECT\r\n\r\nTOPSECRET-BODY\r\n")
    assert caplog.records
    assert "TOPSECRET" not in caplog.text
    assert LEARN_PASSWORD not in caplog.text


# --------------------------------------------------------------------------- #
# Learning (client level); the EAS / EWS move paths are in the device scenarios
# --------------------------------------------------------------------------- #


async def test_learn_posts_to_the_controller_with_the_password(fake: FakeRspamd) -> None:
    client = fake.client(password=LEARN_PASSWORD)
    assert await client.learn("spam", b"spam mime")
    assert await client.learn("ham", b"ham mime")
    (spam,) = fake.learned_spam
    (ham,) = fake.learned_ham
    assert (spam.body, ham.body) == (b"spam mime", b"ham mime")
    assert spam.headers["Password"] == LEARN_PASSWORD
    assert ham.headers["Password"] == LEARN_PASSWORD


async def test_learn_without_a_password_sends_no_password_header(fake: FakeRspamd) -> None:
    assert await fake.client().learn("spam", b"x")
    assert "Password" not in fake.learned_spam[0].headers


async def test_learn_uses_the_explicit_controller_url(fake: FakeRspamd) -> None:
    client = RspamdClient("http://127.0.0.1:1", controller_url=fake.url)
    assert await client.learn("spam", b"x")
    assert len(fake.learned_spam) == 1
    assert fake.checks == []


async def test_learn_failure_is_false_and_a_warning_not_an_error(
    fake: FakeRspamd, caplog: pytest.LogCaptureFixture
) -> None:
    fake.learn_status = 403
    with caplog.at_level(logging.WARNING):
        assert await fake.client(password="wrong").learn("spam", b"x") is False
    (warning,) = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert "learn failed" in warning.getMessage() and "HTTP 403" in warning.getMessage()


async def test_dispatch_returns_at_once_and_teaches_in_the_background(fake: FakeRspamd) -> None:
    fake.learn_gate = asyncio.Event()
    client = fake.client()
    queue = LearnQueue(events=[("spam", b"one"), ("ham", b"two")])
    client.dispatch(queue)  # returns although the controller is holding the request
    await asyncio.sleep(0.2)
    assert [r.body for r in fake.learned_spam] == [b"one"]
    assert fake.learned_ham == []  # sequential: the second waits for the first
    fake.learn_gate.set()
    await client.drain()
    assert [r.body for r in fake.learned_ham] == [b"two"]


async def test_dispatch_of_an_empty_queue_does_nothing(fake: FakeRspamd) -> None:
    client = fake.client()
    client.dispatch(LearnQueue())
    await client.drain()
    assert fake.requests == []


def _item(mime: bytes | None = b"Subject: x\r\n\r\nbody") -> Item:
    return Item(mime_blob=mime)


_JUNK, _INBOX = SpecialFolder.JUNK.value, SpecialFolder.INBOX.value


@pytest.mark.parametrize(
    ("source", "destination", "kind"),
    [
        (_INBOX, _JUNK, "spam"),
        (None, _JUNK, "spam"),  # from a user-made folder
        (SpecialFolder.DELETED.value, _JUNK, "spam"),
        (_JUNK, _INBOX, "ham"),
        (_JUNK, None, None),  # out of Junk, but not to the Inbox
        (_JUNK, SpecialFolder.DELETED.value, None),
        (_INBOX, None, None),
        (_INBOX, SpecialFolder.DELETED.value, None),
        (None, _INBOX, None),
        (_JUNK, _JUNK, None),
    ],
)
def test_learn_queue_moves(source: str | None, destination: str | None, kind: str | None) -> None:
    queue = LearnQueue()
    queue.moved(_item(), source, destination)
    assert [k for k, _ in queue.events] == ([kind] if kind else [])


def test_learn_queue_marked_is_the_classification_whatever_the_folder() -> None:
    queue = LearnQueue()
    queue.marked(_item(b"a"), is_junk=True)
    queue.marked(_item(b"b"), is_junk=False)
    assert queue.events == [("spam", b"a"), ("ham", b"b")]


@pytest.mark.parametrize("mime", [None, b""])
def test_learn_queue_skips_a_message_with_no_stored_mime(mime: bytes | None) -> None:
    queue = LearnQueue()
    queue.moved(_item(mime), _INBOX, _JUNK)
    queue.marked(_item(mime), is_junk=True)
    assert queue.events == []


def test_learn_queue_is_bounded_in_count_and_message_size() -> None:
    queue = LearnQueue()
    queue.moved(_item(b"x" * (LEARN_MAX_BYTES + 1)), _INBOX, _JUNK)
    assert queue.events == []
    for _ in range(LEARN_MAX_EVENTS + 25):
        queue.moved(_item(), _INBOX, _JUNK)
    assert len(queue.events) == LEARN_MAX_EVENTS


async def test_dispatch_keeps_going_after_a_failed_learn(fake: FakeRspamd) -> None:
    fake.learn_status = 500
    client = fake.client()
    client.dispatch(LearnQueue(events=[("spam", b"one"), ("ham", b"two")]))
    await client.drain()
    assert (len(fake.learned_spam), len(fake.learned_ham)) == (1, 1)  # the second was still tried


# --------------------------------------------------------------------------- #
# Inbound SMTP: action -> outcome
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("action", "folder", "status"),
    [
        ("no action", SpecialFolder.INBOX, "No"),
        ("greylist", SpecialFolder.INBOX, "No"),
        ("soft reject", SpecialFolder.INBOX, "No"),
        ("add header", SpecialFolder.JUNK, "Yes"),
        ("rewrite subject", SpecialFolder.JUNK, "Yes"),
    ],
)
async def test_action_decides_the_folder_and_the_stamp(
    users: sessionmaker[Session],
    fake: FakeRspamd,
    action: str,
    folder: SpecialFolder,
    status: str,
) -> None:
    fake.default = (action, 6.5)
    handler = InboundHandler(users, config=_config(fake))
    reply = await _send(handler, _message("Offer"))
    assert reply == "250 Message accepted for delivery"
    other = SpecialFolder.INBOX if folder == SpecialFolder.JUNK else SpecialFolder.JUNK
    assert _stored(users, other) == []
    (blob,) = _stored(users, folder)
    assert blob.startswith(f"X-Spam-Status: {status}, score=6.50 ".encode())
    assert b'action="' + action.encode() + b'"' in blob
    assert b"\r\nX-Spam-Score: 6.50\r\n" in blob
    assert blob.endswith(_message("Offer"))  # the sender's bytes follow untouched


async def test_reject_is_a_permanent_550_at_end_of_data_and_stores_nothing(
    users: sessionmaker[Session], fake: FakeRspamd, caplog: pytest.LogCaptureFixture
) -> None:
    fake.default = ("reject", 25.0)
    handler = InboundHandler(users, config=_config(fake))
    with caplog.at_level(logging.INFO):
        reply = await _send(
            handler,
            _message("TOPSECRET-SUBJECT"),
            rcpts=("bob@example.com", "carol@example.com"),
        )
    assert reply == "550 5.7.1 Message rejected as spam"
    for address in ("bob@example.com", "carol@example.com"):
        assert _stored(users, SpecialFolder.INBOX, address) == []
        assert _stored(users, SpecialFolder.JUNK, address) == []
    with session_scope(users) as session:
        assert session.scalars(select(OutboundMessage)).all() == []  # no bounce is ever queued
    assert any("rejected as spam" in r.getMessage() for r in caplog.records)
    assert "TOPSECRET" not in caplog.text


async def test_gtube_style_mark_rejects_while_ordinary_mail_is_delivered(
    users: sessionmaker[Session], fake: FakeRspamd
) -> None:
    fake.marks[b"GTUBE-STANDARD-ANTI-UBE-TEST-EMAIL"] = ("reject", 99.0)
    handler = InboundHandler(users, config=_config(fake))
    assert (
        await _send(
            handler, _message("t", body="XJS*C4JDBQADN1 GTUBE-STANDARD-ANTI-UBE-TEST-EMAIL")
        )
    ).startswith("550 5.7.1")
    assert (await _send(handler, _message("normal"))).startswith("250")
    assert len(_stored(users, SpecialFolder.INBOX)) == 1


async def test_rspamd_receives_the_transaction_as_the_peer_presented_it(
    users: sessionmaker[Session], fake: FakeRspamd, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[str] = []

    async def resolved(ip: str, **_kw: Any) -> str | None:
        seen.append(ip)
        return "mail.sender.example"

    monkeypatch.setattr(inbound_module, "forward_confirmed_rdns", resolved)
    handler = InboundHandler(users, config=_config(fake))
    content = _message("Hi", extra="Received: from elsewhere (x [1.2.3.4])\r\n")
    await _send(handler, content, rcpts=("bob@example.com", "carol@example.com"))
    assert seen == ["203.0.113.9"]
    (request,) = fake.checks
    assert request.body == content  # before any trace header of ours
    assert request.headers["IP"] == "203.0.113.9"
    assert request.headers["Helo"] == HELO
    assert request.headers["Hostname"] == "mail.sender.example"  # the CLIENT's name, not ours
    assert request.headers["MTA-Name"] == "mx.example.net"  # ours
    assert request.headers["From"] == "sender@sender.example"
    assert request.headers.getall("Rcpt") == ["bob@example.com", "carol@example.com"]
    assert len(request.headers["Queue-Id"]) >= 8


async def test_unresolved_client_name_omits_hostname_and_a_null_sender_is_sent_as_such(
    users: sessionmaker[Session], fake: FakeRspamd
) -> None:
    handler = InboundHandler(users, config=_config(fake))
    await _send(handler, _message("Bounce"), mail_from="")
    (request,) = fake.checks
    assert "Hostname" not in request.headers
    assert request.headers["From"] == "<>"


async def test_mta_name_falls_back_to_the_authserv_id_then_is_omitted(
    users: sessionmaker[Session], fake: FakeRspamd
) -> None:
    handler = InboundHandler(users, config=_config(fake, helo_name=None, authserv_id="mx.auth.id"))
    await _send(handler, _message("a"))
    handler = InboundHandler(users, config=_config(fake, helo_name=None))
    await _send(handler, _message("b"))
    first, second = fake.checks
    assert first.headers["MTA-Name"] == "mx.auth.id"
    assert "MTA-Name" not in second.headers


# --------------------------------------------------------------------------- #
# Inbound SMTP: inbound X-Spam-* headers
# --------------------------------------------------------------------------- #

_FORGED = (
    "X-Spam-Status: No, score=-99.00 required=15.00\r\n"
    "X-Spam-Score: -99\r\n"
    "x-spam-flag: NO\r\n"
    "X-Spamd-Result: default: False [-99.00 / 15.00]\r\n"
    " folded continuation of the forged result\r\n"
)


async def test_inbound_x_spam_headers_are_replaced_by_ours(
    users: sessionmaker[Session], fake: FakeRspamd
) -> None:
    fake.default = ("add header", 7.0)
    handler = InboundHandler(users, config=_config(fake))
    await _send(handler, _message("Forged", extra=_FORGED))
    (blob,) = _stored(users, SpecialFolder.JUNK)
    names = [h.split(":")[0].lower() for h in _headers_of(blob)]
    assert names.count("x-spam-status") == 1 and names.count("x-spam-score") == 1
    assert "x-spam-flag" not in names and "x-spamd-result" not in names
    assert b"-99" not in blob and b"forged result" not in blob
    assert blob.startswith(b'X-Spam-Status: Yes, score=7.00 required=15.00 action="add header"')
    assert blob.endswith(_message("Forged"))  # the sender's own bytes follow untouched


async def test_x_spam_headers_are_stripped_even_when_rspamd_fails_open(
    users: sessionmaker[Session], fake: FakeRspamd
) -> None:
    fake.status = 500
    handler = InboundHandler(users, config=_config(fake))
    await _send(handler, _message("Forged", extra=_FORGED))
    (blob,) = _stored(users, SpecialFolder.INBOX)
    assert blob == _message("Forged")  # forged verdict gone, nothing stamped in its place


async def test_unconfigured_leaves_inbound_x_spam_headers_alone(
    users: sessionmaker[Session],
) -> None:
    handler = InboundHandler(users, config=_config(None))
    content = _message("Forged", extra=_FORGED)
    await _send(handler, content)
    assert _stored(users, SpecialFolder.INBOX) == [content]


# --------------------------------------------------------------------------- #
# Inbound SMTP: Junk if EITHER our DMARC disposition or rspamd says Junk
# --------------------------------------------------------------------------- #


def _dmarc(monkeypatch: pytest.MonkeyPatch, *, fail: bool) -> None:
    monkeypatch.setattr(
        inbound_module,
        "_default_spf_resolver",
        lambda i, s, h: ("fail", "x") if fail else ("pass", ""),
    )
    monkeypatch.setattr(inbound_module, "_default_dkim_dnsfunc", lambda name, timeout=5: None)
    monkeypatch.setattr(
        inbound_module, "_default_dmarc_resolver", lambda name: "v=DMARC1; p=reject; aspf=r"
    )


@pytest.mark.parametrize(
    ("dmarc_fail", "action", "folder"),
    [
        (False, "no action", SpecialFolder.INBOX),
        (False, "add header", SpecialFolder.JUNK),
        (True, "no action", SpecialFolder.JUNK),
        (True, "add header", SpecialFolder.JUNK),
        (True, "greylist", SpecialFolder.JUNK),
        (False, "soft reject", SpecialFolder.INBOX),
    ],
)
async def test_junk_if_either_says_junk(
    users: sessionmaker[Session],
    fake: FakeRspamd,
    monkeypatch: pytest.MonkeyPatch,
    dmarc_fail: bool,
    action: str,
    folder: SpecialFolder,
) -> None:
    _dmarc(monkeypatch, fail=dmarc_fail)
    fake.default = (action, 5.0)
    handler = InboundHandler(
        users, config=_config(fake, inbound_auth_enabled=True, authserv_id="mx.example.net")
    )
    assert (await _send(handler, _message("Mixed"))).startswith("250")
    (blob,) = _stored(users, folder)
    # Both verdicts are stamped: ours (Authentication-Results) and rspamd's.
    assert blob.startswith(b"X-Spam-Status:")
    assert b"Authentication-Results: mx.example.net;" in blob
    assert (b"dmarc=fail" in blob) is dmarc_fail


async def test_a_trusted_arc_override_cannot_clear_an_rspamd_junk_verdict(
    users: sessionmaker[Session], fake: FakeRspamd, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The ARC override is DMARC's (a trusted sealer saw the original pass); it says nothing about
    the content, so rspamd Junk still wins -- while rspamd `no action` leaves the override be."""
    _dmarc(monkeypatch, fail=True)
    monkeypatch.setattr(
        inbound_module, "_arc_override_disposition", lambda disposition, **kw: SpecialFolder.INBOX
    )
    config = _config(fake, inbound_auth_enabled=True, authserv_id="mx.example.net")
    handler = InboundHandler(users, config=config)
    fake.default = ("no action", 0.5)
    await _send(handler, _message("Overridden"))
    fake.default = ("add header", 8.0)
    await _send(handler, _message("Overridden but spam"))
    assert len(_stored(users, SpecialFolder.INBOX)) == 1
    (junk,) = _stored(users, SpecialFolder.JUNK)
    assert b"Overridden but spam" in junk


async def test_dmarc_reject_alone_never_becomes_an_smtp_reject(
    users: sessionmaker[Session], fake: FakeRspamd, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reject only on rspamd `reject`; a DMARC failure stays a Junk delivery (owner ruling)."""
    _dmarc(monkeypatch, fail=True)
    handler = InboundHandler(
        users, config=_config(fake, inbound_auth_enabled=True, authserv_id="mx.example.net")
    )
    assert (await _send(handler, _message("Spoof"))).startswith("250")
    assert len(_stored(users, SpecialFolder.JUNK)) == 1


# --------------------------------------------------------------------------- #
# Inbound SMTP: fail open
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "failure",
    ["timeout", "bad-json", "http-500", "unknown-action", "refused"],
)
async def test_every_failure_delivers_normally_with_a_warning(
    users: sessionmaker[Session],
    fake: FakeRspamd,
    caplog: pytest.LogCaptureFixture,
    failure: str,
) -> None:
    config = _config(fake, rspamd_timeout=0.2)
    if failure == "timeout":
        fake.delay = 1.0
    elif failure == "bad-json":
        fake.raw = b"\x00 not json"
    elif failure == "http-500":
        fake.raw, fake.status = b"{}", 500
    elif failure == "unknown-action":
        fake.raw = b'{"action": "teleport", "score": 1}'
    else:
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            config = _config(None, rspamd_url=f"http://127.0.0.1:{probe.getsockname()[1]}")
    handler = InboundHandler(users, config=config)
    with caplog.at_level(logging.WARNING):
        reply = await _send(handler, _message("Still arrives"))
    assert reply == "250 Message accepted for delivery"
    (blob,) = _stored(users, SpecialFolder.INBOX)
    assert blob == _message("Still arrives")  # delivered exactly as received, nothing stamped
    assert [r for r in caplog.records if r.levelno == logging.WARNING]


async def test_a_failing_rspamd_does_not_override_a_dmarc_junk_disposition(
    users: sessionmaker[Session], fake: FakeRspamd, monkeypatch: pytest.MonkeyPatch
) -> None:
    _dmarc(monkeypatch, fail=True)
    fake.status = 500
    handler = InboundHandler(
        users, config=_config(fake, inbound_auth_enabled=True, authserv_id="mx.example.net")
    )
    await _send(handler, _message("Spoof"))
    assert len(_stored(users, SpecialFolder.JUNK)) == 1


# --------------------------------------------------------------------------- #
# Inbound SMTP: which mail never reaches rspamd
# --------------------------------------------------------------------------- #


async def test_unconfigured_never_calls_rspamd_and_is_byte_identical(
    users: sessionmaker[Session], fake: FakeRspamd
) -> None:
    handler = InboundHandler(users, config=_config(None))
    assert handler._rspamd is None
    content = _message("Plain")
    assert (await _send(handler, content)).startswith("250")
    assert _stored(users, SpecialFolder.INBOX) == [content]
    assert fake.requests == []
    # ... and no config at all (every pre-bundle construction site) is the same.
    bare = InboundHandler(users)
    assert bare._rspamd is None
    await _send(bare, content)
    assert fake.requests == []


async def test_authenticated_submission_and_local_delivery_never_reach_rspamd(
    users: sessionmaker[Session], fake: FakeRspamd
) -> None:
    """alice authenticates on port 25 and mails bob: submission, then a local (internal)
    delivery -- not internet mail. rspamd would have called this one spam."""
    fake.default = ("reject", 99.0)
    handler = InboundHandler(users, config=_config(fake))
    session = _smtp_session(auth="alice@example.com")
    reply = await _send(
        handler,
        _message("Internal", sender="alice@example.com"),
        mail_from="alice@example.com",
        session=session,
    )
    assert reply == "250 Message accepted for delivery"
    assert fake.requests == []
    (blob,) = _stored(users, SpecialFolder.INBOX)
    assert b"X-Spam" not in blob


async def test_server_generated_local_delivery_never_reaches_rspamd(
    users: sessionmaker[Session], fake: FakeRspamd
) -> None:
    """EAS/EWS SendMail to a local recipient goes through ``submit`` -> ``deliver``, which
    has no content-filter hook at all."""
    from pyexchangeserver.smtp.submission import submit

    fake.default = ("reject", 99.0)
    with session_scope(users) as session:
        alice = user_by_address(session, "alice@example.com")
        assert alice is not None and alice.mailbox is not None
        submit(
            session,
            alice.mailbox,
            _message("Mail to bob", sender="alice@example.com"),
            recipients=["bob@example.com"],
        )
    assert len(_stored(users, SpecialFolder.INBOX)) == 1
    assert fake.requests == []


async def test_srs_relay_of_a_rejected_bounce_is_refused_before_queuing(
    users: sessionmaker[Session], fake: FakeRspamd
) -> None:
    """Spammy backscatter to an SRS0 address is refused at DATA like any spam; nothing queues."""
    from pyexchangeserver.smtp.srs import srs_forward

    secret = "srs-test-secret"
    wrapped = srs_forward("orig@ext.example", "example.com", secret)
    recipient = f"{wrapped.split('@', 1)[0]}@example.com"
    fake.default = ("reject", 40.0)
    handler = InboundHandler(
        users, config=_config(fake, srs_secret=secret, srs_domain="example.com")
    )
    reply = await _send(handler, _message("Backscatter", to=recipient), rcpts=(recipient,))
    assert reply.startswith("550 5.7.1")
    with session_scope(users) as session:
        assert session.scalars(select(OutboundMessage)).all() == []
