"""Setup-mode detection, the certificate, the token, the preflight, setup-url."""

from __future__ import annotations

import argparse
import logging
import stat
from pathlib import Path
from typing import cast

import pytest
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.admin import cli
from pyexchangeserver.adminops import deployment
from pyexchangeserver.config import Config
from pyexchangeserver.setup import certificate, preflight, state, token
from pyexchangeserver.store import create_user, session_scope


def _config(
    port: int | None = 8445, state_dir: Path | None = None, database_url: str | None = None
) -> Config:
    if database_url is None:
        return Config(setup_port=port, state_dir=state_dir)
    return Config(setup_port=port, state_dir=state_dir, database_url=database_url)


def test_setup_port_and_state_dir_parse(monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = Config.from_env()
    assert (cfg.setup_port, cfg.state_dir) == (None, None)
    monkeypatch.setenv("PYEXCHANGE_SETUP_PORT", "8445")
    monkeypatch.setenv("PYEXCHANGE_STATE_DIR", "/var/lib/pyexchange")
    cfg = Config.from_env()
    assert cfg.setup_port == 8445 and cfg.state_dir == Path("/var/lib/pyexchange")
    monkeypatch.setenv("PYEXCHANGE_SETUP_PORT", "nope")
    assert "SETUP_PORT" in Config.from_env().web_invalid


def test_setup_mode_only_with_the_port_set(factory: sessionmaker[Session]) -> None:
    assert state.setup_wanted(_config(None), factory) is False
    assert state.setup_wanted(_config(8445), factory) is True


def test_setup_mode_refused_when_any_user_exists(factory: sessionmaker[Session]) -> None:
    with session_scope(factory) as s:
        create_user(s, "someone@example.test", "a password of some length")
    assert state.setup_wanted(_config(8445), factory) is False


def test_setup_mode_refused_once_complete(factory: sessionmaker[Session]) -> None:
    with session_scope(factory) as s:
        state.put(s, state.COMPLETE, "1")
    assert state.setup_wanted(_config(8445), factory) is False


def test_the_port_unset_never_reads_the_database() -> None:
    class Boom:
        def __call__(self) -> object:
            raise AssertionError("the database was opened")

    assert state.setup_wanted(_config(None), cast("sessionmaker[Session]", Boom())) is False


def test_certificate_is_made_once(tmp_path: Path) -> None:
    first = certificate.ensure_setup_certificate(tmp_path, ["192.0.2.7"])
    second = certificate.ensure_setup_certificate(tmp_path)
    assert first.fingerprint == second.fingerprint
    assert len(first.fingerprint.split(":")) == 32
    assert stat.S_IMODE(first.key_path.stat().st_mode) == 0o600
    assert stat.S_IMODE(first.key_path.parent.stat().st_mode) == 0o700
    assert certificate.fingerprint_of(first.cert_path.read_bytes()) == first.fingerprint


def test_token_hash_only_one_hour_and_replaced(factory: sessionmaker[Session]) -> None:
    first = token.mint(factory, now=1000.0)
    with session_scope(factory) as s:
        stored = state.get(s, state.TOKEN) or ""
    assert first not in stored and ":" in stored
    assert token.check(factory, first, now=1000.0 + 3599)
    assert not token.check(factory, first, now=1000.0 + 3600)  # expired
    assert not token.check(factory, "wrong", now=1000.0 + 1)
    assert not token.check(factory, "", now=1000.0 + 1)
    second = token.mint(factory, now=2000.0)
    assert not token.check(factory, first, now=2000.0 + 1)  # a new one replaces the old
    assert token.check(factory, second, now=2000.0 + 1)


def test_token_with_nothing_stored(factory: sessionmaker[Session]) -> None:
    assert not token.check(factory, "anything")


def _probes(**kw: object) -> preflight.Probes:
    async def reach() -> tuple[bool, str]:
        return True, "mx.example.test"

    async def no_dns() -> list[str]:
        return []

    base: dict[str, object] = {
        "now": lambda: 1_800_000_000.0,
        "disk_free": lambda _p: 50 << 30,
        "ram_total": lambda: 4 << 30,
        "which": lambda _n: "/usr/bin/docker",
        "ntp_synchronized": lambda: True,
        "connect_25": reach,
        "local_address": lambda fam: "8.8.4.4" if fam == "4" else None,
        "dns_lookup_public": no_dns,
    }
    base.update(kw)
    return preflight.Probes(**base)  # type: ignore[arg-type]


async def test_preflight_all_good(tmp_path: Path) -> None:
    checks, addresses = await preflight.run_preflight(_probes(), tmp_path)
    assert {c.status for c in checks} == {preflight.OK}
    assert addresses.ipv4 == "8.8.4.4" and addresses.found_by == "interface"


async def test_preflight_problems_are_plain(tmp_path: Path) -> None:
    async def blocked() -> tuple[bool, str]:
        return False, "x"

    async def via_dns() -> list[str]:
        return ["203.0.113.9", "8.8.8.8"]

    probes = _probes(
        now=lambda: 1.0,
        disk_free=lambda _p: 100 << 20,
        ram_total=lambda: 2 << 30,
        which=lambda _n: None,
        connect_25=blocked,
        local_address=lambda fam: "10.0.0.5" if fam == "4" else None,
        dns_lookup_public=via_dns,
    )
    checks, addresses = await preflight.run_preflight(probes, tmp_path)
    by = {c.key: c for c in checks}
    assert by["clock"].status == preflight.FAIL and by["disk"].status == preflight.FAIL
    assert by["docker"].status == preflight.WARN and by["smtp25"].status == preflight.WARN
    assert {c.key for c in preflight.blocking(checks)} == {"clock", "disk"}
    # the 203.0.113.0/24 test net is not global; 8.8.8.8 is the first public answer
    assert addresses.ipv4 == "8.8.8.8" and addresses.found_by == "dns"


async def test_a_server_in_a_container_is_not_told_to_install_docker(tmp_path: Path) -> None:
    """There is no docker program inside, and rspamd runs beside the server, not from its panel."""
    deployment.configure(Config(deployment="docker"))
    try:
        checks, _addresses = await preflight.run_preflight(_probes(which=lambda _n: None), tmp_path)
    finally:
        deployment.configure(Config())
    [docker] = [check for check in checks if check.key == "docker"]
    assert (docker.status, docker.text, docker.fix) == (
        preflight.OK,
        "This server runs in Docker.",
        "",
    )


async def test_no_public_address(tmp_path: Path) -> None:
    probes = _probes(local_address=lambda _f: "10.1.2.3")
    _checks, addresses = await preflight.run_preflight(probes, tmp_path)
    assert (addresses.ipv4, addresses.ipv6) == (None, None)


def test_setup_url_prints_a_new_token(
    factory: sessionmaker[Session], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = _config(8445, state_dir=tmp_path / "state", database_url=str(factory.kw["bind"].url))
    assert cli.cmd_setup_url(cfg, argparse.Namespace()) == 0
    out = capsys.readouterr().out
    assert "Token:" in out and "SHA-256" in out and ":8445/" in out
    first = out.split("Token:")[1].split()[0]
    assert token.check(factory, first)
    cli.cmd_setup_url(cfg, argparse.Namespace())
    assert not token.check(factory, first)  # the second call replaced it


def test_setup_url_refused_without_the_port(
    factory: sessionmaker[Session], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = _config(None, state_dir=tmp_path, database_url=str(factory.kw["bind"].url))
    assert cli.cmd_setup_url(cfg, argparse.Namespace()) == 1
    assert "no setup is waiting" in capsys.readouterr().err


def test_announce_is_the_one_logger_with_the_token(caplog: pytest.LogCaptureFixture) -> None:
    from pyexchangeserver.setup import announce

    with caplog.at_level(logging.DEBUG):
        announce.announce(_config(8445), "SECRET-TOKEN", "AA:BB")
    assert [r.name for r in caplog.records if "SECRET-TOKEN" in r.getMessage()] == [
        "pyexchangeserver.setup.announce"
    ]
