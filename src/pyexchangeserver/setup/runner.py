"""Setup mode's listeners: the setup port (self-signed TLS) and port 80 for ACME.

Nothing else is started: no SMTP, no EAS, no EWS, no webmail. The process exits with status 0 when
the wizard finishes (``Restart=always`` then brings the server up in normal mode with the settings
the wizard stored), and with 2 when it cannot start at all.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import signal
import ssl
from pathlib import Path

from aiohttp import web
from sqlalchemy.orm import Session, sessionmaker

from ..adminops.dnscheck import DnsChecker, DnsPythonResolver
from ..config import Config
from ..direct import (
    IDLE_TIMEOUT,
    CappedRunner,
    ConnectionCap,
    TlsTCPSite,
    acme_app,
)
from ..store import session_scope
from . import announce, state, testhooks, token
from .app import SetupContext, build_app
from .certificate import SetupCertificate, ensure_setup_certificate

log = logging.getLogger(__name__)

SHUTDOWN_TIMEOUT = 10.0


def tls_context(cert: SetupCertificate) -> ssl.SSLContext:
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(cert.cert_path, cert.key_path)
    return context


async def serve_setup(
    ctx: SetupContext,
    *,
    ssl_context: ssl.SSLContext,
    hosts: tuple[str, ...],
    port: int,
    http_port: int,
    ready: asyncio.Event | None = None,
    install_signals: bool = True,
) -> None:
    """Run until the wizard finishes (``ctx.stop``) or SIGINT / SIGTERM."""
    loop = asyncio.get_running_loop()
    if install_signals:
        for sig in (signal.SIGINT, signal.SIGTERM):
            with contextlib.suppress(NotImplementedError, RuntimeError):
                loop.add_signal_handler(sig, ctx.stop.set)
    # The same ceilings and idle timeout as the running server's listeners (direct.py).
    cap = ConnectionCap()
    main = CappedRunner(
        build_app(ctx), cap, shutdown_timeout=SHUTDOWN_TIMEOUT, keepalive_timeout=IDLE_TIMEOUT
    )
    plain = CappedRunner(
        acme_app(ctx.responder, port),
        cap,
        shutdown_timeout=SHUTDOWN_TIMEOUT,
        keepalive_timeout=IDLE_TIMEOUT,
    )
    await main.setup()
    await plain.setup()
    try:
        for host in hosts:
            await TlsTCPSite(main, host, port, ssl_context=ssl_context).start()
        try:
            for host in hosts:
                await web.TCPSite(plain, host, http_port).start()
        except OSError as exc:
            ctx.acme_listener = False
            log.warning(
                "setup: port %d could not be opened (%s): Let's Encrypt cannot reach this "
                "server until it is free",
                http_port,
                exc,
            )
        if ready is not None:
            ready.set()
        await ctx.stop.wait()
    finally:
        await plain.cleanup()
        await main.cleanup()


def run_setup(config: Config, factory: sessionmaker[Session]) -> int:
    """Setup mode: announce, serve until finished. Exit status 0 means "finished"."""
    if config.setup_port is None:
        return 2
    state_dir = config.state_dir
    if state_dir is None:
        log.error("setup: PYEXCHANGE_STATE_DIR is required (where the certificate is kept)")
        return 2
    with session_scope(factory) as session:
        state.claim(session)
    cert = ensure_setup_certificate(Path(state_dir), [announce.setup_host().strip("[]")])
    announce.announce(config, token.mint(factory), cert.fingerprint)
    try:
        hooks = testhooks.load(config)
    except testhooks.HooksRefusedError as exc:
        log.error("setup: %s", exc)
        return 2
    if hooks is None:
        ctx = SetupContext(config=config, factory=factory, checker=DnsChecker(DnsPythonResolver()))
    else:
        log.warning("setup: TEST HOOKS ON (%s): fake DNS, port-25 check and ACME", hooks.path)
        ctx = SetupContext(
            config=config,
            factory=factory,
            checker=DnsChecker(hooks.resolver, cache_seconds=0),
        )
        hooks.install(config, ctx)
    asyncio.run(
        serve_setup(
            ctx,
            ssl_context=tls_context(cert),
            hosts=config.http_host,
            port=config.setup_port,
            http_port=config.direct_http_port,
        )
    )
    log.info("setup: finished" if ctx.finished else "setup: stopped before it finished")
    return 0
