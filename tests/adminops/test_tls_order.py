"""`pyexchange-admin tls-order` orders the direct-TLS certificate of an install that has none
(a restore, a move to a new machine): for the mail and webmail hosts and the autodiscover name of
every mail domain whose DNS leads here, answering the challenge on the direct HTTP port itself,
saved where direct mode and the renewal read it. Against the fake ACME server."""

from __future__ import annotations

import asyncio
import socket
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from aiohttp.test_utils import TestServer

from pyexchangeserver import certrenewal
from pyexchangeserver.admin.cli import main
from pyexchangeserver.adminops.acme import CertStore, leaf_info
from pyexchangeserver.store import create_db_engine, create_session_factory, session_scope
from pyexchangeserver.store.models import MailDomain
from pyexchangeserver.store.schema import ensure_schema_for

from .fake_acme import FakeAcme, in_the_second_certificate

HERE = {"192.0.2.10"}
DNS = {
    "mail.example.com": HERE,
    "webmail.example.com": HERE,
    "autodiscover.example.com": HERE,
    "autodiscover.example.net": HERE,
    "autodiscover.example.org": {"198.51.100.7"},  # elsewhere: not on the certificate yet
}


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def install(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A restored install: three mail domains in the database, no certificate."""
    url = f"sqlite+pysqlite:///{tmp_path / 'cli.db'}"
    engine = create_db_engine(url)
    ensure_schema_for(engine, None)
    with session_scope(create_session_factory(engine)) as session:
        session.add(MailDomain(name="example.com", is_primary=True, mail_host="mail.example.com"))
        session.add(MailDomain(name="example.net"))
        session.add(MailDomain(name="example.org"))
    engine.dispose()
    state = tmp_path / "state"
    monkeypatch.setenv("PYEXCHANGE_DATABASE_URL", url)
    monkeypatch.setenv("PYEXCHANGE_STATE_DIR", str(state))
    monkeypatch.setenv("PYEXCHANGE_DIRECT_WEB_HOST", "webmail.example.com")
    monkeypatch.setenv("PYEXCHANGE_TLS_CERT", str(state / "tls" / "fullchain.pem"))
    monkeypatch.setenv("PYEXCHANGE_TLS_KEY", str(state / "tls" / "privkey.pem"))
    monkeypatch.delenv("PYEXCHANGE_HELO_NAME", raising=False)

    async def resolve(host: str) -> set[str]:
        return set(DNS.get(host, set()))

    monkeypatch.setattr(certrenewal, "resolve_addresses", resolve)
    return state


@pytest.fixture
async def acme(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[FakeAcme]:
    """The fake CA; it fetches the challenge from the port the command answers on."""
    port = _free_port()
    monkeypatch.setenv("PYEXCHANGE_DIRECT_HTTP_PORT", str(port))
    fake = FakeAcme(f"http://127.0.0.1:{port}")
    server = TestServer(fake.app())
    await server.start_server()
    fake.base = str(server.make_url("")).rstrip("/")
    try:
        yield fake
    finally:
        await server.close()


async def _run(argv: list[str]) -> int:
    # the command runs its own event loop, as it does from the shell
    return await asyncio.to_thread(main, argv)


async def test_the_certificate_is_ordered_for_the_hosts_and_the_autodiscover_names_led_here(
    install: Path, acme: FakeAcme, capsys: pytest.CaptureFixture[str]
) -> None:
    rc = await _run(["tls-order", "--directory", acme.base + "/directory"])
    out = capsys.readouterr()
    assert rc == 0, out.err
    chain = CertStore(install / "tls").current_chain()
    assert chain is not None
    _expires, names = leaf_info(chain)
    assert names == {
        "mail.example.com",
        "webmail.example.com",
        "autodiscover.example.com",
        "autodiscover.example.net",
    }
    assert "certificate issued for" in out.out
    assert "PYEXCHANGE_TLS_CERT" not in out.err  # the paths direct mode reads are these ones
    key = install / "tls" / "privkey.pem"
    assert key.stat().st_mode & 0o077 == 0


async def test_a_second_run_keeps_the_certificate_that_is_not_due(
    install: Path, acme: FakeAcme, capsys: pytest.CaptureFixture[str]
) -> None:
    assert await _run(["tls-order", "--directory", acme.base + "/directory"]) == 0
    first = CertStore(install / "tls").current_chain()
    capsys.readouterr()
    assert await _run(["tls-order", "--directory", acme.base + "/directory"]) == 0
    assert "already in place" in capsys.readouterr().out
    assert CertStore(install / "tls").current_chain() == first


async def test_a_damaged_pair_is_replaced_although_it_is_not_due_by_its_date(
    install: Path, acme: FakeAcme, capsys: pytest.CaptureFixture[str]
) -> None:
    """The way out for a server that does not start any more: the command said that the
    certificate was in place."""
    assert await _run(["tls-order", "--directory", acme.base + "/directory"]) == 0
    store = CertStore(install / "tls")
    chain = store.current_chain()
    assert chain is not None
    store.chain_path.write_bytes(chain[: in_the_second_certificate(chain)])
    capsys.readouterr()
    assert await _run(["tls-order", "--directory", acme.base + "/directory"]) == 0
    assert "certificate issued for" in capsys.readouterr().out
    assert store.usable()


async def test_the_hosts_given_on_the_command_line_win(
    install: Path, acme: FakeAcme, monkeypatch: pytest.MonkeyPatch
) -> None:
    dns_more = {**DNS, "mx.example.com": HERE, "web.example.com": HERE}

    async def resolve(host: str) -> set[str]:
        return set(dns_more.get(host, set()))

    monkeypatch.setattr(certrenewal, "resolve_addresses", resolve)
    argv = ["tls-order", "--mail-host", "MX.example.com.", "--webmail-host", "web.example.com"]
    assert await _run([*argv, "--directory", acme.base + "/directory"]) == 0
    chain = CertStore(install / "tls").current_chain()
    assert chain is not None
    _expires, names = leaf_info(chain)
    assert {"mx.example.com", "web.example.com"} <= names
    assert "mail.example.com" not in names


async def test_a_refused_challenge_is_one_message_and_no_certificate(
    install: Path, acme: FakeAcme, capsys: pytest.CaptureFixture[str]
) -> None:
    acme.fail_challenge = "the challenge answer was not found"
    rc = await _run(["tls-order", "--directory", acme.base + "/directory"])
    err = capsys.readouterr().err
    assert rc == 1
    assert err.startswith("the certificate could not be ordered:")
    assert "Traceback" not in err
    assert CertStore(install / "tls").current_chain() is None


def test_without_a_webmail_host_nothing_is_ordered(
    install: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("PYEXCHANGE_DIRECT_WEB_HOST")
    assert main(["tls-order"]) == 1
    assert "--webmail-host" in capsys.readouterr().err
    assert CertStore(install / "tls").current_chain() is None
