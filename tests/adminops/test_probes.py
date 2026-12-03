"""Inbound mail probes (adminops/probes.py and the hook in smtp/inbound.py)."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta

import pytest
from aiosmtpd.smtp import Envelope
from aiosmtpd.smtp import Session as SmtpSession
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.adminops import probes
from pyexchangeserver.config import Config
from pyexchangeserver.smtp import inbound as inbound_module
from pyexchangeserver.smtp.inbound import InboundHandler
from pyexchangeserver.store import create_user, session_scope
from pyexchangeserver.store.models import Item, MailDomain, MailProbe

SUBJECT = "very secret subject 8f3a"
BODY = "very secret body 51cc"
MAIL = (
    f"From: alice@sender.example\r\nTo: x@example.test\r\nSubject: {SUBJECT}\r\n"
    f"Message-ID: <p@sender.example>\r\nDate: Fri, 16 Oct 2026 10:00:00 +0000\r\n\r\n{BODY}\r\n"
).encode()


@pytest.fixture
def domain(factory: sessionmaker[Session]) -> str:
    with session_scope(factory) as s:
        s.add(MailDomain(name="example.test", is_primary=True))
    return "example.test"


@pytest.fixture(autouse=True)
def _no_dns(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(inbound_module, "_default_spf_resolver", lambda i, s, h: ("pass", ""))
    monkeypatch.setattr(inbound_module, "_default_dkim_dnsfunc", lambda name, timeout=5: None)
    monkeypatch.setattr(inbound_module, "_default_dmarc_resolver", lambda name: None)


# ---------------------------------------------------------------- the module


def test_open_makes_an_unguessable_address_valid_for_30_minutes(
    factory: sessionmaker[Session], domain: str
) -> None:
    now = datetime(2026, 11, 6, 12, 0, tzinfo=UTC)
    with session_scope(factory) as s:
        probe = probes.open_probe(s, "Example.Test.", "admin@example.test", now=now)
        address, pid = probe.address, probe.id
        assert probe.expires_at - now == timedelta(minutes=30)
    local, _, host = address.partition("@")
    assert host == domain and local.startswith("probe-") and len(local) >= len("probe-") + 20
    with session_scope(factory) as s:
        assert probes.find_open(s, address.upper(), now=now) == pid
        assert probes.find_open(s, "probe-guess@example.test", now=now) is None
        view = probes.read_probe(s, pid, now=now)
        assert view is not None and view.state == "open" and view.result == {}


def test_one_open_probe_per_domain_and_unknown_domain(
    factory: sessionmaker[Session], domain: str
) -> None:
    now = datetime(2026, 11, 6, 12, 0, tzinfo=UTC)
    with session_scope(factory) as s:
        first = probes.open_probe(s, domain, "a", now=now)
        with pytest.raises(probes.ProbeAlreadyOpen) as raised:
            probes.open_probe(s, domain, "a", now=now + timedelta(minutes=29))
        assert raised.value.probe.id == first.id
        with pytest.raises(probes.ProbeError):
            probes.open_probe(s, "other.test", "a", now=now)
        later = probes.open_probe(s, domain, "a", now=now + timedelta(minutes=31))
        assert later.id != first.id and later.address != first.address


def test_expired_and_answered_probes_are_not_open(
    factory: sessionmaker[Session], domain: str
) -> None:
    now = datetime(2026, 11, 6, 12, 0, tzinfo=UTC)
    with session_scope(factory) as s:
        probe = probes.open_probe(s, domain, "a", now=now)
        pid, address = probe.id, probe.address
        assert probes.record_result(s, pid, {"spf": "pass"}, now=now + timedelta(minutes=1))
        assert not probes.record_result(s, pid, {"spf": "fail"}, now=now + timedelta(minutes=2))
        assert probes.find_open(s, address, now=now + timedelta(minutes=2)) is None
        view = probes.read_probe(s, pid, now=now + timedelta(minutes=3))
        assert view is not None and view.state == "received" and view.result == {"spf": "pass"}
        # a new one can be opened now that this is answered
        again = probes.open_probe(s, domain, "a", now=now + timedelta(minutes=3))
        assert not probes.record_result(s, again.id, {}, now=now + timedelta(minutes=40))
        assert probes.find_open(s, again.address, now=now + timedelta(minutes=40)) is None
        expired = probes.read_probe(s, again.id, now=now + timedelta(minutes=40))
        assert expired is not None and expired.state == "expired"


def test_purge_removes_old_probes_only(factory: sessionmaker[Session], domain: str) -> None:
    now = datetime(2026, 11, 6, 12, 0, tzinfo=UTC)
    with session_scope(factory) as s:
        old = probes.open_probe(s, domain, "a", now=now - timedelta(hours=3))
        fresh = probes.open_probe(s, domain, "a", now=now)
        old_id, fresh_id = old.id, fresh.id
        assert probes.purge_expired(s, now=now) == 1
        assert probes.read_probe(s, old_id, now=now) is None
        assert probes.read_probe(s, fresh_id, now=now) is not None


# ---------------------------------------------------------------- the inbound hook


def _smtp_session(*, tls: bool = True, ip: str = "203.0.113.9") -> SmtpSession:
    session = SmtpSession(asyncio.get_running_loop())
    session.peer = (ip, 25)  # ty: ignore[invalid-assignment]
    session.host_name = "mx.sender.example"
    session.ssl = {"cipher": "x"} if tls else None
    return session


def _envelope(content: bytes = MAIL) -> Envelope:
    env = Envelope()
    env.mail_from = "alice@sender.example"
    env.content = content
    return env


def _open(factory: sessionmaker[Session], now: datetime | None = None) -> tuple[int, str]:
    with session_scope(factory) as s:
        probe = probes.open_probe(s, "example.test", "admin", now=now)
        return probe.id, probe.address


def _view(factory: sessionmaker[Session], pid: int) -> probes.ProbeView:
    with session_scope(factory) as s:
        view = probes.read_probe(s, pid)
        assert view is not None
        return view


def _counts(factory: sessionmaker[Session]) -> int:
    with session_scope(factory) as s:
        return s.scalar(select(func.count()).select_from(Item)) or 0


async def test_a_probe_mail_is_recorded_and_discarded(
    factory: sessionmaker[Session], domain: str
) -> None:
    pid, address = _open(factory)
    handler = InboundHandler(factory, config=Config(authserv_id="mx.example.test"))
    env = _envelope()
    assert await handler.handle_RCPT(None, _smtp_session(), env, address, []) == "250 OK"
    reply = await handler.handle_DATA(None, _smtp_session(), env)
    assert reply == "250 Message accepted for delivery"
    view = _view(factory, pid)
    assert view.state == "received" and view.received_at is not None
    assert view.result["source_ip"] == "203.0.113.9"
    assert view.result["tls"] is True
    assert (view.result["spf"], view.result["dkim"], view.result["dmarc"]) == (
        "pass",
        "none",
        "none",
    )
    assert _counts(factory) == 0
    with session_scope(factory) as s:  # nothing of the message is kept anywhere in the probe row
        row = s.scalars(select(MailProbe)).one()
        assert SUBJECT not in row.result_json and BODY not in row.result_json
        assert set(json.loads(row.result_json)) == {
            "received_at",
            "source_ip",
            "tls",
            "spf",
            "dkim",
            "dmarc",
        }


async def test_a_probe_over_plain_smtp_records_no_tls(
    factory: sessionmaker[Session], domain: str
) -> None:
    pid, address = _open(factory)
    handler = InboundHandler(factory)
    env = _envelope()
    await handler.handle_RCPT(None, _smtp_session(tls=False), env, address, [])
    await handler.handle_DATA(None, _smtp_session(tls=False), env)
    assert _view(factory, pid).result["tls"] is False


async def test_an_expired_or_answered_probe_is_an_ordinary_unknown_recipient(
    factory: sessionmaker[Session], domain: str
) -> None:
    handler = InboundHandler(factory)
    _, stale = _open(factory, now=datetime.now(UTC) - timedelta(hours=2))
    env = _envelope()
    reply = await handler.handle_RCPT(None, _smtp_session(), env, stale, [])
    assert reply == f"550 5.1.1 <{stale}>: recipient not found"
    assert env.rcpt_tos == []
    # an address nobody opened, with the probe look, is refused the same way
    guess = "probe-0123456789abcdef0123@example.test"
    assert (await handler.handle_RCPT(None, _smtp_session(), env, guess, [])).startswith(
        "550 5.1.1"
    )
    # answered: the second mail to it is refused
    _, address = _open(factory)
    env1 = _envelope()
    assert await handler.handle_RCPT(None, _smtp_session(), env1, address, []) == "250 OK"
    await handler.handle_DATA(None, _smtp_session(), env1)
    env2 = _envelope()
    assert (await handler.handle_RCPT(None, _smtp_session(), env2, address, [])).startswith("550")


async def test_a_probe_mixed_with_real_recipients_still_delivers_to_the_real_ones(
    factory: sessionmaker[Session], domain: str
) -> None:
    with session_scope(factory) as s:
        create_user(s, "bob@example.test", "pw")
    pid, address = _open(factory)
    handler = InboundHandler(factory, config=Config(authserv_id="mx.example.test"))
    env = _envelope()
    for rcpt in ("bob@example.test", address):
        assert await handler.handle_RCPT(None, _smtp_session(), env, rcpt, []) == "250 OK"
    assert await handler.handle_DATA(None, _smtp_session(), env) == (
        "250 Message accepted for delivery"
    )
    assert _view(factory, pid).state == "received"
    assert _counts(factory) == 1  # bob's copy, and none for the probe
    with session_scope(factory) as s:
        item = s.scalars(select(Item)).one()
        assert item.mime_blob is not None and SUBJECT.encode() in item.mime_blob


async def test_ordinary_mail_is_untouched_by_the_hook(
    factory: sessionmaker[Session], domain: str
) -> None:
    with session_scope(factory) as s:
        create_user(s, "bob@example.test", "pw")
        create_user(s, "probe-bob@example.test", "pw")  # a real user that looks like a probe
    handler = InboundHandler(factory)
    env = _envelope()
    assert await handler.handle_RCPT(None, _smtp_session(), env, "bob@example.test", []) == "250 OK"
    assert (
        await handler.handle_RCPT(None, _smtp_session(), env, "probe-bob@example.test", [])
        == "250 OK"
    )
    await handler.handle_DATA(None, _smtp_session(), env)
    assert _counts(factory) == 2
    assert not hasattr(env, "pyx_probes") or env.pyx_probes is None  # type: ignore[attr-defined]


def test_probe_verdicts_reads_only_the_first_authentication_results() -> None:
    stamped = (
        b"Authentication-Results: mx.example.test; spf=pass smtp.mailfrom=a@b;\r\n"
        b"\tdkim=fail reason=x; dmarc=fail header.from=b\r\n"
        b"Received: from x\r\n"
        b"Authentication-Results: other; spf=fail; dkim=pass; dmarc=pass\r\n\r\nspf=softfail"
    )
    assert inbound_module.probe_verdicts(stamped) == {
        "spf": "pass",
        "dkim": "fail",
        "dmarc": "fail",
    }
    assert inbound_module.probe_verdicts(b"Subject: x\r\n\r\n") == {
        "spf": "none",
        "dkim": "none",
        "dmarc": "none",
    }
