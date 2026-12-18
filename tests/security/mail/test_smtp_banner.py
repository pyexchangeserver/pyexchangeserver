"""The SMTP greeting and EHLO name this server's public host name and nothing else.

aiosmtpd greets with ``220 <host> Python SMTP <version>`` and answers EHLO with ``250-<host>``,
where ``<host>`` is ``socket.getfqdn()``. On the box that is the hosting provider's default server
name, next to the name and version of the SMTP library, to anyone who connects to 25, 587 or 465.
The listeners now take the name from ``PYEXCHANGE_HELO_NAME`` (the name outbound mail already says
EHLO with) and a bare ``ESMTP`` after it: ``220 mail.example.test ESMTP``.

Like ``tests/security/ops/test_smtps_listener.py`` it drives the listeners ``main()``
really binds (the
``web.run_app`` call captured, the start-up hooks run by an ``AppRunner``; nothing is
re-implemented), so what is tested includes the step from the configuration to each of the three
listener types, with the connection limits on (the ``GuardedSMTP`` objects) and off (the plain
ones). Loopback is never limited, so the limits being on does not stand in the test client's way.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import re
import socket
import ssl
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path

import aiosmtpd
import aiosmtplib
import pytest
import trustme
from aiohttp import web

from pyexchangeserver import __main__ as server_main

HOST = "127.0.0.1"
#: The public name the tests configure: not a name any machine is likely to have.
HELO = "mail.example.test"
#: What the greeting says after the host name.
IDENT = "ESMTP"
LISTENERS = ["25", "587", "465"]


@dataclass(frozen=True)
class Served:
    #: The port of each listener, by role (``LISTENERS``).
    ports: dict[str, int]
    #: Trusts the CA of the server's certificate.
    client_ctx: ssl.SSLContext


def _free_ports(count: int) -> list[int]:
    socks = [socket.socket() for _ in range(count)]
    try:
        for sock in socks:
            sock.bind((HOST, 0))
        return [sock.getsockname()[1] for sock in socks]
    finally:
        for sock in socks:
            sock.close()


@contextlib.asynccontextmanager
async def _served(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, env: dict[str, str]
) -> AsyncIterator[Served]:
    """The listeners ``main()`` binds on 25, 587 and 465 (loopback, ephemeral ports).

    ``env`` adds ``PYEXCHANGE_*`` settings to the ones every test needs; no other ``PYEXCHANGE_*``
    variable is set."""
    for name in [n for n in os.environ if n.startswith("PYEXCHANGE_")]:
        monkeypatch.delenv(name)
    ca = trustme.CA()
    leaf = ca.issue_cert("localhost", HOST)
    cert, key = tmp_path / "cert.pem", tmp_path / "key.pem"
    leaf.private_key_and_cert_chain_pem.write_to_path(str(cert))
    leaf.private_key_pem.write_to_path(str(key))
    client_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ca.configure_trust(client_ctx)
    ports = dict(zip(LISTENERS, _free_ports(len(LISTENERS)), strict=True))
    settings = {
        "DATABASE_URL": f"sqlite+pysqlite:///{tmp_path / 'mail5.db'}",
        "TLS_CERT": str(cert),
        "TLS_KEY": str(key),
        "SMTP_HOST": HOST,
        "SMTP_PORT": str(ports["25"]),
        "MSA_HOST": HOST,
        "MSA_SUBMISSION_PORT": str(ports["587"]),
        "MSA_SMTPS_PORT": str(ports["465"]),
        **env,
    }
    for name, value in settings.items():
        monkeypatch.setenv(f"PYEXCHANGE_{name}", value)
    monkeypatch.setattr(server_main, "_configure_logging", lambda _config: None)
    captured: list[web.Application] = []
    monkeypatch.setattr(server_main.web, "run_app", lambda app, **_kw: captured.append(app))
    assert server_main.main([]) == 0
    (app,) = captured
    runner = web.AppRunner(app)
    await runner.setup()  # runs the startup hooks: the SMTP / MSA binds
    try:
        yield Served(ports, client_ctx)
    finally:
        await runner.cleanup()


async def _greeting_and_ehlo(served: Served, listener: str) -> tuple[str, list[str]]:
    """The greeting line, and the lines of the answer to EHLO, of one listener (465 speaks TLS from
    the first byte)."""
    port = served.ports[listener]
    tls = served.client_ctx if listener == "465" else None
    async with asyncio.timeout(10):
        reader, writer = await asyncio.open_connection(
            HOST, port, ssl=tls, server_hostname=HOST if tls else None
        )
        try:
            greeting = (await reader.readline()).decode("ascii").rstrip("\r\n")
            writer.write(b"EHLO client.example\r\n")
            await writer.drain()
            lines: list[str] = []
            while True:
                line = (await reader.readline()).decode("ascii").rstrip("\r\n")
                lines.append(line)
                if line.startswith("250 ") or not line:  # the last line of the answer, or EOF
                    return greeting, lines
        finally:
            writer.close()
            with contextlib.suppress(ConnectionError, ssl.SSLError):
                await writer.wait_closed()


def _mentions(text: str, name: str) -> bool:
    """``name`` as a word of ``text``, not inside a longer one (``smtp`` is not in ``ESMTP``)."""
    return re.search(rf"(?<![\w.-]){re.escape(name)}(?![\w-])", text, re.IGNORECASE) is not None


@pytest.mark.parametrize("limits", ["0", "1"])
@pytest.mark.parametrize("mx_auth", [None, "1", "invalid"])
async def test_mx_auth_requires_opt_in_after_starttls(
    limits: str, mx_auth: str | None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = {"SMTP_LIMITS": limits}
    if mx_auth is not None:
        env["SMTP_MX_AUTH"] = mx_auth
    async with _served(tmp_path, monkeypatch, env=env) as served:
        for role in ("25", "587"):
            async with aiosmtplib.SMTP(
                hostname=HOST,
                port=served.ports[role],
                tls_context=served.client_ctx,
                start_tls=False,
            ) as client:
                await client.ehlo()
                assert client.supports_extension("starttls")
                assert not client.supports_extension("auth")
                await client.starttls()
                await client.ehlo()
                enabled = role == "587" or mx_auth == "1"
                assert client.supports_extension("auth") is enabled
                if not enabled:
                    assert "AUTH" not in (await client.help()).split()
                    for mechanism in (b"LOGIN", b"PLAIN"):
                        assert (await client.execute_command(b"AUTH", mechanism)).code == 500


async def test_mx_auth_opt_in_needs_a_certificate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = {"SMTP_MX_AUTH": "1", "TLS_CERT": "", "TLS_KEY": ""}
    async with (
        _served(tmp_path, monkeypatch, env=env) as served,
        aiosmtplib.SMTP(hostname=HOST, port=served.ports["25"]) as client,
    ):
        await client.ehlo()
        assert not client.supports_extension("starttls")
        assert not client.supports_extension("auth")
        assert (await client.execute_command(b"AUTH", b"LOGIN")).code == 500


def _machine_leaks(lines: list[str], carried: str) -> list[str]:
    """The names of this machine that ``lines`` still hold once ``carried``, the one name they are
    meant to hold, is taken out (a machine called ``mail`` does not fail ``mail.example.test``)."""
    text = "\n".join(lines).replace(carried, "")
    machine = socket.gethostname()
    names = {machine, machine.split(".")[0], socket.getfqdn()}
    return [name for name in sorted(names) if name and _mentions(text, name)]


def _library_leaks(lines: list[str]) -> list[str]:
    """The name and the version of the SMTP library that ``lines`` hold."""
    text = "\n".join(lines).lower()
    words = ("Python SMTP", "aiosmtpd", aiosmtpd.__version__)
    return [word for word in words if word.lower() in text]


def _is_role(listener: str, ehlo: list[str]) -> bool:
    """Whether the answer to EHLO is that of the listener asked for, so that a test cannot pass by
    talking to another one: 25 and 587 offer STARTTLS before TLS; 465 is TLS already, so it offers
    AUTH and no STARTTLS."""
    offered = {word for line in ehlo for word in line[4:].split()[:1]}
    if listener == "465":
        return "AUTH" in offered and "STARTTLS" not in offered
    return "STARTTLS" in offered


@pytest.mark.parametrize("limits", ["limits_on", "limits_off"])
@pytest.mark.parametrize("listener", LISTENERS)
async def test_the_greeting_and_ehlo_hold_the_public_name_and_nothing_else(
    listener: str, limits: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On each listener, with the connection limits on and off: the 220 line is
    ``220 <PYEXCHANGE_HELO_NAME> ESMTP`` and the first line of the EHLO answer is
    ``250-<PYEXCHANGE_HELO_NAME>``, with no machine name and no SMTP library or version in
    either."""
    env = {"HELO_NAME": HELO, **({"SMTP_LIMITS": "0"} if limits == "limits_off" else {})}
    async with _served(tmp_path, monkeypatch, env=env) as served:
        greeting, ehlo = await _greeting_and_ehlo(served, listener)
    assert _is_role(listener, ehlo), f"harness: not the {listener} role: {ehlo}"
    seen = [greeting, *ehlo]
    leaks = [f"machine name {n!r}" for n in _machine_leaks(seen, HELO)]
    leaks += [f"library {w!r}" for w in _library_leaks(seen)]
    assert not leaks, f"{listener} shows {', '.join(leaks)}: {greeting!r}, {ehlo[0]!r}"
    assert greeting == f"220 {HELO} {IDENT}"
    assert ehlo[0] == f"250-{HELO}"


@pytest.mark.parametrize("listener", LISTENERS)
async def test_without_a_helo_name_the_host_name_is_as_before_and_the_library_is_gone(
    listener: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``PYEXCHANGE_HELO_NAME`` unset (tests, development): the host name stays aiosmtpd's own
    default, the machine's FQDN, which is the name the outbound relay then says EHLO with as well;
    only the library and its version leave the greeting."""
    async with _served(tmp_path, monkeypatch, env={}) as served:
        greeting, ehlo = await _greeting_and_ehlo(served, listener)
    assert _is_role(listener, ehlo), f"harness: not the {listener} role: {ehlo}"
    assert greeting == f"220 {socket.getfqdn()} {IDENT}"
    assert ehlo[0] == f"250-{socket.getfqdn()}"
    assert not _library_leaks([greeting, *ehlo])
