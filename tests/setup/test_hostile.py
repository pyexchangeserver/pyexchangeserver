"""The hostile tests of the setup app (written before the steps behind them)."""

from __future__ import annotations

import logging
import time
from pathlib import Path

import aiohttp
import pytest
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.setup import token

from .harness import running

ROUTES_GET = [
    "/step/preflight",
    "/step/preflight/run",
    "/step/domain",
    "/step/dns",
    "/step/dns/matrix",
    "/step/dns/zone",
    "/step/tls",
    "/step/tls/status",
    "/step/account",
    "/step/twostep",
    "/step/components",
    "/step/finish",
    "/no/such/page",
]
ROUTES_POST = [
    "/step/preflight",
    "/step/domain",
    "/step/dns",
    "/step/tls",
    "/step/tls/done",
    "/step/account",
    "/step/twostep",
    "/step/twostep/ack",
    "/step/components",
    "/step/components/rspamd",
    "/finish",
]


async def test_no_token_every_route_answers_the_token_page(
    tmp_path: Path, factory: sessionmaker[Session]
) -> None:
    async with running(tmp_path, factory) as b:
        for path in ROUTES_GET:
            resp = await b.get(path)
            assert resp.status == 401, path
            assert 'name="token"' in resp.body_text, path
        for path in ROUTES_POST:
            # a right Origin, and with and without a made-up CSRF token: still the token page
            for csrf in (None, "guess"):
                resp = await b.post(path, {"x": "1"}, csrf=csrf)
                assert resp.status == 401, path
                assert 'name="token"' in resp.body_text, path
        root = await b.get("/")
        assert root.status == 200 and 'name="token"' in root.body_text
        assert not b.http.cookie_jar.filter_cookies(aiohttp.client.URL(b.base))


async def test_wrong_token_is_refused_and_sets_no_cookie(
    tmp_path: Path, factory: sessionmaker[Session]
) -> None:
    async with running(tmp_path, factory) as b:
        token.mint(factory)
        for bad in ("", "nope", "A" * 5000):
            resp = await b.post("/token", {"token": bad}, csrf=None)
            assert resp.status == 401
            assert "Set-Cookie" not in resp.headers
        resp = await b.get("/step/domain")
        assert resp.status == 401


async def test_expired_token_is_refused(tmp_path: Path, factory: sessionmaker[Session]) -> None:
    async with running(tmp_path, factory) as b:
        old = token.mint(factory, now=time.time() - 3601)
        resp = await b.post("/token", {"token": old}, csrf=None)
        assert resp.status == 401 and "Set-Cookie" not in resp.headers


async def test_wrong_token_tries_are_delayed_but_the_right_token_always_passes(
    tmp_path: Path, factory: sessionmaker[Session]
) -> None:
    """It used to be a 429 for the right token after five wrong tries (a lock-out anyone
    could cause). Now the wrong tries are delayed and never blocked."""
    async with running(tmp_path, factory) as b:

        async def no_wait(_seconds: float) -> None:
            return None

        b.ctx.sleep = no_wait
        good = token.mint(factory)
        for _ in range(5):
            assert (await b.post("/token", {"token": "wrong"}, csrf=None)).status == 401
        resp = await b.post("/token", {"token": good}, csrf=None)
        assert resp.status == 303 and "Set-Cookie" in resp.headers


async def test_token_post_with_a_forged_origin_is_refused(
    tmp_path: Path, factory: sessionmaker[Session]
) -> None:
    async with running(tmp_path, factory) as b:
        good = token.mint(factory)
        for origin in ("https://evil.example", "null", None, "http://127.0.0.1", b.base + ".evil"):
            resp = await b.post("/token", {"token": good}, csrf=None, origin=origin)
            assert resp.status == 403, origin
            assert "Set-Cookie" not in resp.headers


async def test_forged_origin_and_csrf_on_a_signed_in_post(
    tmp_path: Path, factory: sessionmaker[Session]
) -> None:
    async with running(tmp_path, factory) as b:
        await b.sign_in()
        page = await b.get("/step/domain")
        assert page.status == 200 and b.csrf
        data = {"domain": "example.com"}
        for origin in ("https://evil.example", "null", None, "https://127.0.0.1:1"):
            assert (await b.post("/step/domain", data, origin=origin)).status == 403, origin
        for csrf in (None, "", "guess"):
            assert (await b.post("/step/domain", data, csrf=csrf)).status == 403, csrf
        resp = await b.post("/step/domain", data, headers={"Sec-Fetch-Site": "cross-site"})
        assert resp.status == 403
        # nothing was written by any of those
        from pyexchangeserver.setup import state
        from pyexchangeserver.store import session_scope

        with session_scope(factory) as s:
            assert state.step_data(s, "domain") == {}


async def test_security_headers_on_every_kind_of_answer(
    tmp_path: Path, factory: sessionmaker[Session]
) -> None:
    async with running(tmp_path, factory) as b:
        for path in ("/", "/step/domain", "/no/such/page"):
            resp = await b.get(path)
            h = resp.headers
            assert "script-src 'self'" in h["Content-Security-Policy"], path
            assert "frame-ancestors 'none'" in h["Content-Security-Policy"]
            assert h["X-Content-Type-Options"] == "nosniff"
            assert h["Referrer-Policy"] == "same-origin"
            assert h["Cache-Control"] == "no-store"
        resp = await b.post("/token", {"token": "x"}, csrf=None)
        assert "Content-Security-Policy" in resp.headers


async def test_the_cookie_is_httponly_secure_strict(
    tmp_path: Path, factory: sessionmaker[Session]
) -> None:
    async with running(tmp_path, factory) as b:
        secret = token.mint(factory)
        resp = await b.post("/token", {"token": secret}, csrf=None)
        cookie = resp.headers["Set-Cookie"]
        assert "HttpOnly" in cookie and "Secure" in cookie and "SameSite=Strict" in cookie
        assert secret not in cookie


async def test_the_token_is_never_logged_except_by_the_announcement(
    tmp_path: Path, factory: sessionmaker[Session], caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    async with running(tmp_path, factory) as b:
        secret = token.mint(factory)
        await b.post("/token", {"token": secret + "x"}, csrf=None)  # a near miss
        await b.post("/token", {"token": secret}, csrf=None)
        await b.get("/step/domain")
        await b.get("/no/such/page")
    for record in caplog.records:
        text = record.getMessage() + str(record.args) + str(record.exc_text)
        assert secret not in text, record.name


async def test_pages_have_no_inline_script_or_style(
    tmp_path: Path, factory: sessionmaker[Session]
) -> None:
    import re

    async with running(tmp_path, factory) as b:
        await b.sign_in()
        for path in ("/step/preflight", "/step/domain", "/step/dns", "/step/finish"):
            await b.get(path)
        pages = "\n".join(b.seen)
    assert pages
    assert not re.search(r"<script(?![^>]*\ssrc=)", pages)
    assert not re.search(r"\sstyle=", pages) and "<style" not in pages
    assert not re.search(r"\son[a-z]+=", pages)


async def test_a_replayed_session_finds_nothing_after_finish(
    tmp_path: Path, factory: sessionmaker[Session]
) -> None:
    async with running(tmp_path, factory) as b:
        await b.sign_in()
        cookies = {c.key: c.value for c in b.http.cookie_jar}
        b.ctx.finished = True
        for path in ("/", "/step/domain", "/step/finish", "/static/x/css/setup.css"):
            resp = await b.get(path)
            assert resp.status == 404, path
        resp = await b.post("/finish", {})
        assert resp.status == 404
        assert cookies  # the cookie was real; there is simply nothing left to use it on
