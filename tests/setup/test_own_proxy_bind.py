"""P-1: own-proxy mode must not leave plaintext listeners public.

The wizard wrote no ``HTTP_HOST`` or ``WEB_HOST`` in own-proxy mode and ``config`` defaults both to
``0.0.0.0``, so the protocol and web apps served plain HTTP on public ports. The wizard now asks for
the address to listen on (an IP, loopback by default), writes both, and says how SMTP gets its
certificate (the proxy's certificate does not reach port 25)."""

from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.adminops import settings
from pyexchangeserver.config import Config
from pyexchangeserver.setup import state
from pyexchangeserver.store import session_scope

from .harness import running
from .test_wizard import _through_domain

PROXY = {"mode": "proxy", "proxies": "172.18.0.0/16", "web_port": "8444"}


def _config(factory: sessionmaker[Session]) -> Config:
    with session_scope(factory) as s:
        overlay = settings.read_overlay(s)
    return Config.from_env(overlay)


async def test_the_old_overlay_left_both_listeners_public() -> None:
    """What was stored before the fix (P-1 confirmed): no bind address, so the defaults."""
    config = Config.from_env(
        {
            "WEB_PORT": "8444",
            "WEB_ORIGIN": "https://webmail.example.com",
            "TRUSTED_PROXIES": "10.0.0.5",
        }
    )
    assert config.http_host == ("0.0.0.0",) and config.web_host == ("0.0.0.0",)


async def test_own_proxy_binds_loopback_by_default(
    tmp_path: Path, factory: sessionmaker[Session]
) -> None:
    async with running(tmp_path, factory) as b:
        await _through_domain(b)
        assert (await b.post("/step/tls", PROXY)).status == 303
        config = _config(factory)
        assert config.http_host == ("127.0.0.1",) and config.web_host == ("127.0.0.1",)
        with session_scope(factory) as s:
            assert state.get(s, "HTTP_HOST") == "127.0.0.1"
            assert state.get(s, "WEB_HOST") == "127.0.0.1"
            assert state.step_data(s, "tls")["bind"] == "127.0.0.1"


@pytest.mark.parametrize("bind", ["172.17.0.1", "10.1.2.3", "::1", "fd00::5", "100.64.1.2"])
async def test_a_loopback_private_or_shared_address_is_taken(
    tmp_path: Path, factory: sessionmaker[Session], bind: str
) -> None:
    async with running(tmp_path, factory) as b:
        await _through_domain(b)
        assert (await b.post("/step/tls", {**PROXY, "bind": bind})).status == 303
        config = _config(factory)
        assert config.http_host == (bind,) and config.web_host == (bind,)


@pytest.mark.parametrize(
    "bind",
    [
        "0.0.0.0",
        "::",
        "8.8.8.8",
        "2001:4860:4860::8888",
        "example.com",
        "1.2.3",
        "127.0.0.1,0.0.0.0",
        "a b",
    ],
)
async def test_a_wildcard_public_or_unparsable_address_is_refused(
    tmp_path: Path, factory: sessionmaker[Session], bind: str
) -> None:
    async with running(tmp_path, factory) as b:
        await _through_domain(b)
        resp = await b.post("/step/tls", {**PROXY, "bind": bind})
        assert resp.status == 400
        assert "private" in resp.body_text or "loopback" in resp.body_text
        with session_scope(factory) as s:
            assert state.get(s, "HTTP_HOST") is None and state.get(s, "WEB_PORT") is None


async def test_the_form_asks_for_the_address_and_explains_smtp(
    tmp_path: Path, factory: sessionmaker[Session]
) -> None:
    async with running(tmp_path, factory) as b:
        await _through_domain(b)
        page = await b.get("/step/tls")
        assert 'name="bind"' in page.body_text and 'value="127.0.0.1"' in page.body_text
        assert "PYEXCHANGE_TLS_CERT" in page.body_text and "PYEXCHANGE_TLS_KEY" in page.body_text
        assert "port 25" in page.body_text


async def test_the_finish_page_repeats_the_smtp_certificate_instructions(
    tmp_path: Path, factory: sessionmaker[Session]
) -> None:
    async with running(tmp_path, factory) as b:
        await _through_domain(b)
        assert (await b.post("/step/tls", {**PROXY, "bind": "172.17.0.1"})).status == 303
        page = await b.get("/step/finish")
        assert "172.17.0.1" in page.body_text and "PYEXCHANGE_TLS_CERT" in page.body_text


def test_the_bind_settings_are_wizard_settings() -> None:
    assert {"HTTP_HOST", "WEB_HOST"} <= settings.WIZARD_KEYS


async def test_the_wizards_certificate_choice_does_not_write_a_bind_address(
    tmp_path: Path, factory: sessionmaker[Session]
) -> None:
    """Direct mode owns its listeners (443 and 80 on the host); the bind address is not its."""
    async with running(tmp_path, factory) as b:
        await _through_domain(b)

        async def issue(_n: list[str], _e: str | None) -> None:
            return None

        b.ctx.issue = issue
        await b.post("/step/tls", {"mode": "letsencrypt"})
        with session_scope(factory) as s:
            assert state.get(s, "HTTP_HOST") is None
