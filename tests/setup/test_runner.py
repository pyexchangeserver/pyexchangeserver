"""Setup mode in ``__main__``, and the two listeners."""

from __future__ import annotations

import asyncio
import socket
import ssl
from pathlib import Path

import aiohttp
import pytest
from sqlalchemy.orm import Session, sessionmaker

from adminops.fake_dns import FakeResolver
from pyexchangeserver import __main__ as entry
from pyexchangeserver.adminops.dnscheck import DnsChecker
from pyexchangeserver.config import Config
from pyexchangeserver.setup import certificate, runner
from pyexchangeserver.setup.app import SetupContext
from pyexchangeserver.store import create_user, session_scope

from .harness import make_config


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _db_env(monkeypatch: pytest.MonkeyPatch, factory: sessionmaker[Session]) -> None:
    monkeypatch.setenv("PYEXCHANGE_DATABASE_URL", str(factory.kw["bind"].url))
    # main() would set the "pyexchangeserver" logger's level for the rest of the process (the other
    # tests that call it do this too), and later tests that expect the default level would fail.
    monkeypatch.setattr(entry, "_configure_logging", lambda _config: None)


@pytest.mark.parametrize("host", [None, "127.0.0.1"])
def test_main_runs_only_the_wizard_in_setup_mode(
    monkeypatch: pytest.MonkeyPatch, factory: sessionmaker[Session], host: str | None
) -> None:
    _db_env(monkeypatch, factory)
    monkeypatch.setenv("PYEXCHANGE_SETUP_PORT", "8445")
    if host:
        monkeypatch.setenv("PYEXCHANGE_HTTP_HOST", host)
    called: list[str] = []

    def record_setup(config: Config, _factory: sessionmaker[Session]) -> int:
        assert config.http_host == (host or "0.0.0.0",)
        called.append("setup")
        return 0

    monkeypatch.setattr(runner, "run_setup", record_setup)
    # anything else main() would start must not be reached
    monkeypatch.setattr(entry, "build_eas_app", lambda *a, **k: called.append("eas"))
    assert entry.main([]) == 0
    assert called == ["setup"]


def test_main_with_a_user_does_not_enter_setup_mode(
    monkeypatch: pytest.MonkeyPatch, factory: sessionmaker[Session]
) -> None:
    _db_env(monkeypatch, factory)
    monkeypatch.setenv("PYEXCHANGE_SETUP_PORT", "8445")
    with session_scope(factory) as s:
        create_user(s, "someone@example.test", "a password of some length")
    called: list[str] = []
    monkeypatch.setattr(runner, "run_setup", lambda _c, _f: called.append("setup") or 0)

    class ReachedError(Exception):
        pass

    def stop(*_a: object, **_k: object) -> None:
        raise ReachedError

    monkeypatch.setattr(entry, "build_eas_app", stop)
    with pytest.raises(ReachedError):
        entry.main([])
    assert called == []


def test_main_with_the_port_unset_never_asks_for_setup(
    monkeypatch: pytest.MonkeyPatch, factory: sessionmaker[Session]
) -> None:
    _db_env(monkeypatch, factory)
    called: list[str] = []
    monkeypatch.setattr(runner, "run_setup", lambda _c, _f: called.append("setup") or 0)

    class ReachedError(Exception):
        pass

    def stop(*_a: object, **_k: object) -> None:
        raise ReachedError

    monkeypatch.setattr(entry, "build_eas_app", stop)
    with pytest.raises(ReachedError):
        entry.main([])
    assert called == []


async def test_both_listeners_serve_and_stop_when_the_wizard_finishes(
    tmp_path: Path, factory: sessionmaker[Session]
) -> None:
    config = make_config(tmp_path, factory)
    ctx = SetupContext(
        config=config, factory=factory, checker=DnsChecker(FakeResolver(), cache_seconds=0)
    )
    cert = certificate.ensure_setup_certificate(tmp_path / "state")
    port, http_port = _free_port(), _free_port()
    ready = asyncio.Event()
    task = asyncio.create_task(
        runner.serve_setup(
            ctx,
            ssl_context=runner.tls_context(cert),
            hosts=("127.0.0.1",),
            port=port,
            http_port=http_port,
            ready=ready,
            install_signals=False,
        )
    )
    await asyncio.wait_for(ready.wait(), 5)
    off = ssl.create_default_context()
    off.check_hostname, off.verify_mode = False, ssl.CERT_NONE
    async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(ssl=off)) as http:
        page = await http.get(f"https://127.0.0.1:{port}/")
        assert page.status == 200 and 'name="token"' in await page.text()
        # port 80's twin: ACME answers, everything else goes to the setup port
        ctx.responder.add("tok123", "tok123.thumb")
        acme = await http.get(f"http://127.0.0.1:{http_port}/.well-known/acme-challenge/tok123")
        assert acme.status == 200 and await acme.text() == "tok123.thumb"
        other = await http.get(f"http://127.0.0.1:{http_port}/x", allow_redirects=False)
        assert other.status == 308 and other.headers["Location"].endswith(f":{port}/x")
    assert ctx.acme_listener
    ctx.stop.set()
    await asyncio.wait_for(task, 5)


async def test_a_busy_port_80_is_survivable_and_remembered(
    tmp_path: Path, factory: sessionmaker[Session]
) -> None:
    config = make_config(tmp_path, factory)
    ctx = SetupContext(
        config=config, factory=factory, checker=DnsChecker(FakeResolver(), cache_seconds=0)
    )
    cert = certificate.ensure_setup_certificate(tmp_path / "state")
    busy = socket.socket()
    busy.bind(("127.0.0.1", 0))
    busy.listen()
    ready = asyncio.Event()
    task = asyncio.create_task(
        runner.serve_setup(
            ctx,
            ssl_context=runner.tls_context(cert),
            hosts=("127.0.0.1",),
            port=_free_port(),
            http_port=int(busy.getsockname()[1]),
            ready=ready,
            install_signals=False,
        )
    )
    try:
        await asyncio.wait_for(ready.wait(), 5)
        assert ctx.acme_listener is False
    finally:
        ctx.stop.set()
        await asyncio.wait_for(task, 5)
        busy.close()
