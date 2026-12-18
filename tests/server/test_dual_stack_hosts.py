"""Dual-stack (IPv4+IPv6) listener host configuration.

Context: asyncio forces ``socket.IPV6_V6ONLY, True`` on unconditionally for
every ``AF_INET6`` socket it opens (see ``asyncio/base_events.py`` around line
1557 in CPython 3.12) — so binding the IPv6 wildcard ``::`` alone is IPv6-ONLY,
never dual-stack, regardless of the ``net.ipv6.bindv6only`` sysctl. The fix
(``Config.smtp_host`` et al. becoming a comma-parsed tuple of hosts, one socket
bound per host — see ``pyexchangeserver.config._parse_hosts`` and
``pyexchangeserver.__main__._bind_per_host``) is exercised here at two levels:

* ``Config.from_env`` parsing (single value unchanged, multi-value, whitespace
  and trailing commas tolerated).
* the ``__main__`` binding helpers' partial-failure tolerance, using fake
  ``bind_one`` callables (no real sockets needed).
"""

from __future__ import annotations

import logging

import pytest

from pyexchangeserver.config import Config, _parse_hosts

# --------------------------------------------------------------------------- #
# _parse_hosts
# --------------------------------------------------------------------------- #


def test_parse_hosts_single_value_unchanged() -> None:
    """The backward-compatibility fence: a bare single host must parse to
    exactly the one-element tuple it always implicitly was."""
    assert _parse_hosts("0.0.0.0") == ("0.0.0.0",)


def test_parse_hosts_multi_value() -> None:
    assert _parse_hosts("0.0.0.0,::") == ("0.0.0.0", "::")


def test_parse_hosts_whitespace_and_trailing_comma_tolerated() -> None:
    assert _parse_hosts(" 0.0.0.0 , :: , ") == ("0.0.0.0", "::")


def test_parse_hosts_empty_string_yields_empty_tuple() -> None:
    assert _parse_hosts("") == ()
    assert _parse_hosts(" , , ") == ()


# --------------------------------------------------------------------------- #
# Config.from_env
# --------------------------------------------------------------------------- #


def test_unconfigured_listeners_are_loopback_only() -> None:
    config = Config()
    assert config.http_host == config.web_host == ("127.0.0.1",)
    assert config.smtp_host == config.msa_host == ("127.0.0.1",)
    assert not hasattr(config, "imap_host")  # IMAP was removed
    assert not config.smtp_mx_auth


@pytest.mark.parametrize(
    "env_name,attr",
    [
        ("PYEXCHANGE_HTTP_HOST", "http_host"),
        ("PYEXCHANGE_SMTP_HOST", "smtp_host"),
        ("PYEXCHANGE_MSA_HOST", "msa_host"),
    ],
)
def test_config_from_env_single_host_value_unchanged(
    monkeypatch: pytest.MonkeyPatch, env_name: str, attr: str
) -> None:
    """Every existing single-value deployment (e.g. PYEXCHANGE_SMTP_HOST=0.0.0.0,
    or PYEXCHANGE_SMTP_HOST=127.0.0.1 for local dev) must keep resolving to the
    exact one-host tuple it resolved to before multi-host support existed."""
    monkeypatch.setenv(env_name, "127.0.0.1")
    config = Config.from_env()
    assert getattr(config, attr) == ("127.0.0.1",)


@pytest.mark.parametrize(
    "env_name,attr",
    [
        ("PYEXCHANGE_HTTP_HOST", "http_host"),
        ("PYEXCHANGE_SMTP_HOST", "smtp_host"),
        ("PYEXCHANGE_MSA_HOST", "msa_host"),
    ],
)
def test_config_from_env_multi_host_value(
    monkeypatch: pytest.MonkeyPatch, env_name: str, attr: str
) -> None:
    """The deploy-target value: "0.0.0.0, ::" gets BOTH an IPv4 and an IPv6
    host, in order, for dual-stack binding."""
    monkeypatch.setenv(env_name, "0.0.0.0, ::")
    config = Config.from_env()
    assert getattr(config, attr) == ("0.0.0.0", "::")


def test_config_from_env_host_whitespace_and_trailing_comma_tolerated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PYEXCHANGE_SMTP_HOST", " 0.0.0.0 , :: ,")
    config = Config.from_env()
    assert config.smtp_host == ("0.0.0.0", "::")


def test_config_from_env_unset_falls_back_to_single_host_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name in ("SMTP_HOST", "HTTP_HOST", "WEB_HOST", "MSA_HOST", "TRUSTED_PROXIES", "DIRECT_TLS"):
        monkeypatch.delenv(f"PYEXCHANGE_{name}", raising=False)
    config = Config.from_env()
    assert config.http_host == config.web_host == ("127.0.0.1",)
    assert config.smtp_host == config.msa_host == ("127.0.0.1",)


@pytest.mark.parametrize("deployment", ["docker", ""])
def test_installed_listeners_follow_the_wizard_mode(deployment: str) -> None:
    setup = {"SETUP_PORT": "8445", "DEPLOYMENT": deployment}
    config = Config.from_env(setup)
    assert config.setup_host == ("0.0.0.0",)
    assert config.http_host == ("127.0.0.1",)
    direct = Config.from_env({**setup, "DIRECT_TLS": "1"})
    assert direct.http_host == direct.smtp_host == direct.msa_host == ("0.0.0.0",)
    proxy = Config.from_env({**setup, "TRUSTED_PROXIES": "10.0.0.2", "HTTP_HOST": "10.0.0.1"})
    assert proxy.http_host == proxy.web_host == ("10.0.0.1",)
    assert proxy.smtp_host == proxy.msa_host == ("0.0.0.0",)
    assert proxy.listener_startup_errors() == ()


# --------------------------------------------------------------------------- #
# __main__._bind_per_host / _bind_required: partial-bind-failure tolerance
# --------------------------------------------------------------------------- #


class _FakeServer:
    def __init__(self, host: str) -> None:
        self.host = host

    def close(self) -> None:
        pass


async def test_bind_per_host_all_succeed_binds_every_host(
    caplog: pytest.LogCaptureFixture,
) -> None:
    from pyexchangeserver.__main__ import _bind_per_host

    async def bind_one(host: str) -> _FakeServer:
        return _FakeServer(host)

    servers = await _bind_per_host("TEST", ("0.0.0.0", "::"), bind_one)
    assert [s.host for s in servers] == ["0.0.0.0", "::"]
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


async def test_bind_per_host_partial_failure_warns_and_keeps_survivor(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The chosen partial-bind-failure behaviour: one bad host degrades to a
    WARNING (naming the host) while every other host still binds — a two-host
    "0.0.0.0, ::" config on a box with no IPv6 route must not lose IPv4."""
    from pyexchangeserver.__main__ import _bind_per_host

    async def bind_one(host: str) -> _FakeServer:
        if host == "::":
            raise OSError("Address family not supported by protocol")
        return _FakeServer(host)

    servers = await _bind_per_host("TEST", ("0.0.0.0", "::"), bind_one)
    assert [s.host for s in servers] == ["0.0.0.0"]
    assert any(r.levelno == logging.WARNING for r in caplog.records)
    assert "::" in caplog.text


async def test_bind_per_host_all_fail_returns_empty_list() -> None:
    from pyexchangeserver.__main__ import _bind_per_host

    async def bind_one(host: str) -> _FakeServer:
        raise OSError("nope")

    servers = await _bind_per_host("TEST", ("0.0.0.0", "::"), bind_one)
    assert servers == []


async def test_bind_required_raises_when_every_host_fails() -> None:
    """Mandatory listeners (SMTP/MSA): a TOTAL bind failure must still
    raise, matching the pre-existing behaviour when the sole configured host
    failed to bind — a silently-not-listening core protocol is worse than a
    loud startup abort."""
    from pyexchangeserver.__main__ import _bind_required

    async def bind_one(host: str) -> _FakeServer:
        raise OSError("nope")

    with pytest.raises(RuntimeError, match="TEST"):
        await _bind_required("TEST", ("0.0.0.0",), bind_one)


async def test_bind_required_tolerates_partial_failure(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Mandatory listeners still only WARN, not raise, when at least one host
    of a multi-host list bound successfully."""
    from pyexchangeserver.__main__ import _bind_required

    async def bind_one(host: str) -> _FakeServer:
        if host == "::":
            raise OSError("nope")
        return _FakeServer(host)

    servers = await _bind_required("TEST", ("0.0.0.0", "::"), bind_one)
    assert [s.host for s in servers] == ["0.0.0.0"]
    assert any(r.levelno == logging.WARNING for r in caplog.records)
