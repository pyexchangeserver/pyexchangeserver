"""A real setup server on a random port (self-signed TLS), and a client that behaves like a
browser: it keeps the cookie, sends a matching Origin and the page's CSRF token."""

from __future__ import annotations

import re
import ssl
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import aiohttp
from aiohttp import web
from multidict import CIMultiDictProxy
from sqlalchemy.orm import Session, sessionmaker

from adminops.fake_dns import FakeResolver
from pyexchangeserver.adminops.acme import CertStore, IssuedCertificate
from pyexchangeserver.adminops.dnscheck import DnsChecker
from pyexchangeserver.adminops.helperclient import HelperClient
from pyexchangeserver.config import Config
from pyexchangeserver.setup import certificate, preflight, token
from pyexchangeserver.setup.app import SetupContext, build_app
from pyexchangeserver.setup.runner import tls_context

CSRF_META = re.compile(r'name="csrf-token" content="([^"]+)"')


def good_probes() -> preflight.Probes:
    async def reach() -> tuple[bool, str]:
        return True, "mx.example.test"

    async def no_dns() -> list[str]:
        return []

    return preflight.Probes(
        now=lambda: 1_800_000_000.0,
        disk_free=lambda _p: 50 << 30,
        ram_total=lambda: 4 << 30,
        which=lambda _n: None,
        ntp_synchronized=lambda: True,
        connect_25=reach,
        local_address=lambda fam: "8.8.4.4" if fam == "4" else None,
        dns_lookup_public=no_dns,
    )


def make_config(tmp_path: Path, factory: sessionmaker[Session]) -> Config:
    return Config(
        setup_port=8445,
        state_dir=tmp_path / "state",
        dkim_dir=tmp_path / "dkim",
        database_url=str(factory.kw["bind"].url),
    )


async def fake_issue(config: Config, names: list[str], _email: str | None) -> None:
    """Stands in for Let's Encrypt: a certificate for ``names`` under the state directory."""
    chain, key = certificate._make(names, [])
    from datetime import UTC, datetime, timedelta

    CertStore(Path(config.state_dir or ".") / "tls").save(
        IssuedCertificate(tuple(names), chain, key, datetime.now(UTC) + timedelta(days=90))
    )


@dataclass
class Reply:
    status: int
    headers: CIMultiDictProxy[str]
    body_text: str


@dataclass
class Browser:
    base: str
    http: aiohttp.ClientSession
    ctx: SetupContext
    csrf: str = ""
    seen: list[str] = field(default_factory=list)  # every body fetched, for page-wide checks

    @property
    def origin(self) -> str:
        return self.base

    async def get(self, path: str, **kw: Any) -> Reply:
        resp = await self.http.get(self.base + path, allow_redirects=False, **kw)
        body = await resp.text()
        self.seen.append(body)
        found = CSRF_META.search(body)
        if found:
            self.csrf = found.group(1)
        return Reply(resp.status, resp.headers, body)

    async def post(
        self,
        path: str,
        data: dict[str, str] | None = None,
        *,
        origin: str | None = "ok",
        csrf: str | None = "ok",
        headers: dict[str, str] | None = None,
    ) -> Reply:
        form = dict(data or {})
        if csrf == "ok":
            form["csrf_token"] = self.csrf
        elif csrf is not None:
            form["csrf_token"] = csrf
        hdrs = dict(headers or {})
        if origin == "ok":
            hdrs["Origin"] = self.origin
        elif origin is not None:
            hdrs["Origin"] = origin
        resp = await self.http.post(
            self.base + path, data=form, headers=hdrs, allow_redirects=False
        )
        body = await resp.text()
        self.seen.append(body)
        return Reply(resp.status, resp.headers, body)

    async def sign_in(self) -> str:
        secret = token.mint(self.ctx.factory)
        resp = await self.post("/token", {"token": secret}, csrf=None)
        assert resp.status == 303, resp.status
        await self.get("/")
        return secret


@asynccontextmanager
async def running(
    tmp_path: Path, factory: sessionmaker[Session], *, resolver: FakeResolver | None = None
) -> AsyncIterator[Browser]:
    config = make_config(tmp_path, factory)
    ctx = SetupContext(
        config=config,
        factory=factory,
        checker=DnsChecker(resolver or FakeResolver(), cache_seconds=0),
        probes=good_probes(),
        helper=lambda: HelperClient(str(tmp_path / "no-such.sock")),  # the real client, no socket
        exit_delay=0.05,
    )

    async def issue(names: list[str], email: str | None) -> None:
        await fake_issue(config, names, email)

    ctx.issue = issue
    cert = certificate.ensure_setup_certificate(tmp_path / "state")
    runner = web.AppRunner(build_app(ctx), access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0, ssl_context=tls_context(cert))
    await site.start()
    port = runner.addresses[0][1]
    ssl_off = ssl.create_default_context()
    ssl_off.check_hostname = False
    ssl_off.verify_mode = ssl.CERT_NONE
    jar = aiohttp.CookieJar(unsafe=True)
    async with aiohttp.ClientSession(
        connector=aiohttp.TCPConnector(ssl=ssl_off), cookie_jar=jar
    ) as http:
        try:
            yield Browser(f"https://127.0.0.1:{port}", http, ctx)
        finally:
            await runner.cleanup()
