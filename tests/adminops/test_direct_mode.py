"""Direct mode (one 443 listener by Host, port 80 for ACME and redirects, peer IPs)."""

from __future__ import annotations

import asyncio
import datetime as dt
import socket
import ssl
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import make_mocked_request
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from pyexchangeserver.accesslog import AccessRecord
from pyexchangeserver.adminops.acme import ChallengeResponder
from pyexchangeserver.authlimit import AuthRateLimiter
from pyexchangeserver.config import Config
from pyexchangeserver.direct import HostDispatchRunner, host_name, serve_direct
from pyexchangeserver.eas.auth import AuthError
from pyexchangeserver.httpguard import HttpAuthGuard

WEB_HOST = "webmail.example.test"


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    import os

    for name in list(os.environ):
        if name.startswith("PYEXCHANGE_"):
            monkeypatch.delenv(name)


# ---------------------------------------------------------------- configuration


def test_direct_settings_default_off_and_parse(monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = Config.from_env()
    assert (cfg.direct_tls, cfg.direct_web_host) == (False, None)
    monkeypatch.setenv("PYEXCHANGE_DIRECT_TLS", "1")
    monkeypatch.setenv("PYEXCHANGE_DIRECT_WEB_HOST", "Webmail.Example.Test.")
    cfg = Config.from_env()
    assert cfg.direct_tls and cfg.direct_web_host == WEB_HOST
    assert (cfg.direct_https_port, cfg.direct_http_port) == (443, 80)


def _web_config(
    *,
    web_port: int | None = None,
    direct_tls: bool = False,
    direct_web_host: str | None = None,
    tls_cert: Path | None = None,
    tls_key: Path | None = None,
) -> Config:
    return Config(
        web_origin="https://webmail.example.test",
        web_port=web_port,
        direct_tls=direct_tls,
        direct_web_host=direct_web_host,
        tls_cert=tls_cert,
        tls_key=tls_key,
    )


def test_web_startup_errors_ask_for_proxies_only_outside_direct_mode() -> None:
    proxied = _web_config(web_port=8444)
    assert any("TRUSTED_PROXIES" in e for e in proxied.web_startup_errors())
    direct = _web_config(
        direct_tls=True,
        direct_web_host=WEB_HOST,
        tls_cert=Path("/c"),
        tls_key=Path("/k"),
    )
    assert direct.web_startup_errors() == ()  # no web_port, no trusted proxies: fine
    assert not any("TRUSTED_PROXIES" in e for e in direct.web_startup_errors())


def test_direct_mode_needs_a_web_host_and_a_certificate() -> None:
    errors = _web_config(direct_tls=True).web_startup_errors()
    assert any("DIRECT_WEB_HOST" in e for e in errors)
    assert any("TLS_CERT" in e for e in errors)


def test_off_changes_nothing() -> None:
    assert Config().web_startup_errors() == ()
    assert _web_config().web_startup_errors() == ()  # no web_port: web off, as before


# ---------------------------------------------------------------- the guard


def _req(peer: str, **headers: str) -> web.Request:
    return make_mocked_request("POST", "/signin", headers=headers).clone(remote=peer)


def test_direct_guard_is_active_and_keyed_on_the_peer() -> None:
    limiter = AuthRateLimiter()
    guard = HttpAuthGuard.from_config(Config(direct_tls=True), limiter)
    assert guard.enabled
    assert not HttpAuthGuard.from_config(Config(), limiter).enabled
    forged = {"X-Real-IP": "9.9.9.9", "X-Forwarded-For": "8.8.8.8, 7.7.7.7"}
    assert guard.client_address(_req("203.0.113.5", **forged)) == "203.0.113.5"
    assert guard.limiter_key(_req("203.0.113.5", **forged)) == limiter.key_for("203.0.113.5")


def test_forged_headers_neither_dodge_nor_cause_a_block() -> None:
    limiter = AuthRateLimiter()
    guard = HttpAuthGuard.from_config(Config(direct_tls=True), limiter)
    for n in range(10):  # one peer rotating forged client addresses: still one client
        record = AccessRecord(proto="WEB")
        with (
            pytest.raises(AuthError),
            guard.attempt_credentials(
                _req("203.0.113.5", **{"X-Real-IP": f"10.0.0.{n}"}),
                record,
                "alice@example.test",
                f"wrong-{n}",
                record_success=True,
            ),
        ):
            raise AuthError("wrong")
        assert record.ip == "203.0.113.5"
    assert limiter.blocked_for("203.0.113.5") > 0
    for victim in ("10.0.0.1", "9.9.9.9"):  # the forged addresses were never counted
        assert limiter.blocked_for(victim) == 0
    # another peer is not blocked, whatever header it sends
    other = AccessRecord(proto="WEB")
    with guard.attempt_credentials(
        _req("198.51.100.1", **{"X-Real-IP": "203.0.113.5"}),
        other,
        "bob@example.test",
        "pw",
        record_success=True,
    ):
        pass
    assert other.ip == "198.51.100.1"


# ---------------------------------------------------------------- the listeners


def test_host_name() -> None:
    assert host_name("Webmail.Example.Test:443") == WEB_HOST
    assert host_name("[::1]:443") == "::1"
    assert host_name(None) == "" and host_name("") == ""


def _cert(tmp_path: Path) -> ssl.SSLContext:
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, WEB_HOST)])
    now = dt.datetime.now(dt.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(days=1))
        .not_valid_after(now + dt.timedelta(days=1))
        .sign(key, hashes.SHA256())
    )
    (tmp_path / "c.pem").write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    (tmp_path / "k.pem").write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption(),
        )
    )
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(tmp_path / "c.pem", tmp_path / "k.pem")
    return ctx


def _ports(n: int) -> list[int]:
    socks = [socket.socket() for _ in range(n)]
    try:
        for s in socks:
            s.bind(("127.0.0.1", 0))
        return [s.getsockname()[1] for s in socks]
    finally:
        for s in socks:
            s.close()


def _make_app(name: str, limit: int, events: list[str], guard: HttpAuthGuard) -> web.Application:
    @web.middleware
    async def tag(request: web.Request, handler: Callable[..., Awaitable[web.StreamResponse]]):  # noqa: ANN202
        response = await handler(request)
        response.headers["X-App"] = name
        return response

    async def echo(request: web.Request) -> web.Response:
        body = await request.read()
        return web.Response(text=f"{name}:{len(body)}")

    async def who(request: web.Request) -> web.Response:
        return web.Response(text=guard.client_address(request) or "?")

    async def started(_app: web.Application) -> None:
        events.append(f"start-{name}")

    async def cleaned(_app: web.Application) -> None:
        events.append(f"cleanup-{name}")

    app = web.Application(middlewares=[tag], client_max_size=limit)
    app.router.add_post("/echo", echo)
    app.router.add_get("/who", who)
    app.on_startup.append(started)
    app.on_cleanup.append(cleaned)
    return app


class Direct:
    def __init__(self, https: int, http: int, responder: ChallengeResponder) -> None:
        self.https, self.http, self.responder = https, http, responder
        self.events: list[str] = []

    def url(self, port: int, path: str) -> str:
        return f"http{'s' if port == self.https else ''}://127.0.0.1:{port}{path}"


@pytest.fixture
async def direct(tmp_path: Path) -> AsyncIterator[Direct]:
    https, http = _ports(2)
    guard = HttpAuthGuard.from_config(Config(direct_tls=True), AuthRateLimiter())
    state = Direct(https, http, ChallengeResponder())
    protocol = _make_app("protocol", 100, state.events, guard)
    web_app = _make_app("web", 1000, state.events, guard)
    stop, ready = asyncio.Event(), asyncio.Event()
    task = asyncio.create_task(
        serve_direct(
            protocol,
            web_app,
            web_host=WEB_HOST,
            hosts=("127.0.0.1",),
            https_port=https,
            http_port=http,
            ssl_context=_cert(tmp_path),
            responder=state.responder,
            shutdown_timeout=1.0,
            stop=stop,
            ready=ready,
        )
    )
    await asyncio.wait_for(ready.wait(), 10)
    yield state
    stop.set()
    await asyncio.wait_for(task, 10)


async def _get(
    url: str,
    host: str | None = None,
    *,
    method: str = "GET",
    data: bytes | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, str, dict[str, str]]:
    sent = dict(headers or {})
    if host:
        sent["Host"] = host
    async with (
        aiohttp.ClientSession() as s,
        s.request(method, url, headers=sent, data=data, ssl=False, allow_redirects=False) as r,
    ):
        return r.status, await r.text(), dict(r.headers)


async def test_one_listener_dispatches_by_host(direct: Direct) -> None:
    url = direct.url(direct.https, "/echo")
    status, text, headers = await _get(url, WEB_HOST, method="POST", data=b"abc")
    assert (status, text, headers["X-App"]) == (200, "web:3", "web")
    status, text, headers = await _get(url, WEB_HOST.upper() + ":443", method="POST", data=b"a")
    assert headers["X-App"] == "web"
    for host in ("mail.example.test", "127.0.0.1", "evil.test"):
        status, text, headers = await _get(url, host, method="POST", data=b"abc")
        assert (status, text, headers["X-App"]) == (200, "protocol:3", "protocol")
    assert {"start-protocol", "start-web"} <= set(direct.events)


async def test_each_app_keeps_its_own_body_limit(direct: Direct) -> None:
    url = direct.url(direct.https, "/echo")
    big = b"x" * 500
    status, _, _ = await _get(url, "mail.example.test", method="POST", data=big)
    assert status == 413  # the protocol app allows 100 bytes
    status, text, _ = await _get(url, WEB_HOST, method="POST", data=big)
    assert (status, text) == (200, "web:500")  # the web app allows 1000
    status, _, _ = await _get(url, WEB_HOST, method="POST", data=b"x" * 2000)
    assert status == 413


async def test_forged_client_headers_are_ignored_on_both_apps(direct: Direct) -> None:
    forged = {"X-Real-IP": "9.9.9.9", "X-Forwarded-For": "8.8.8.8"}
    for host in (WEB_HOST, "mail.example.test"):
        _, text, _ = await _get(direct.url(direct.https, "/who"), host, headers=forged)
        assert text == "127.0.0.1"


async def test_port_80_answers_acme_and_redirects_the_rest(direct: Direct) -> None:
    direct.responder.add("tok-1", "tok-1.thumb")
    status, text, headers = await _get(
        direct.url(direct.http, "/.well-known/acme-challenge/tok-1"), WEB_HOST
    )
    assert (status, text) == (200, "tok-1.thumb") and headers["Content-Type"].startswith(
        "text/plain"
    )
    status, _, _ = await _get(direct.url(direct.http, "/.well-known/acme-challenge/nope"), WEB_HOST)
    assert status == 404
    # a Host without a port came in on the public port 80: the standard 443, whatever port the
    # server listens on (Docker maps 80 and 443 to 8080 and 8443)
    status, _, headers = await _get(direct.url(direct.http, "/mail/x?y=1"), "mail.example.test")
    assert status == 308
    assert headers["Location"] == "https://mail.example.test/mail/x?y=1"
    # a client that named a port is sent to the listener's own https port
    named = f"mail.example.test:{direct.http}"
    status, _, headers = await _get(direct.url(direct.http, "/mail/x?y=1"), named)
    assert headers["Location"] == f"https://mail.example.test:{direct.https}/mail/x?y=1"
    _, _, headers = await _get(direct.url(direct.http, "/a"), f"[2001:db8::1]:{direct.http}")
    assert headers["Location"] == f"https://[2001:db8::1]:{direct.https}/a"
    _, _, headers = await _get(direct.url(direct.http, "/a"), "[2001:db8::1]")
    assert headers["Location"] == "https://[2001:db8::1]/a"
    status, _, _ = await _get(direct.url(direct.http, "/x"), WEB_HOST, method="POST", data=b"")
    assert status == 405


async def test_shutdown_runs_both_apps_cleanups(tmp_path: Path) -> None:
    events: list[str] = []
    guard = HttpAuthGuard()
    runner = HostDispatchRunner(
        _make_app("p", 10, events, guard),
        _make_app("w", 10, events, guard),
        WEB_HOST,
        shutdown_timeout=1.0,
    )
    await runner.setup()
    await runner.cleanup()
    assert events[:2] == ["start-p", "start-w"]
    assert sorted(events[2:]) == ["cleanup-p", "cleanup-w"]
