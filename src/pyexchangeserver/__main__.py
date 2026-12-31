"""``pyexchange`` entry point — runs the HTTP front ends, SMTP inbound, and relay.

One asyncio process hosts the HTTPS endpoints (EAS at
``/Microsoft-Server-ActiveSync``, POX Autodiscover, EWS at
``/EWS/Exchange.asmx``), an aiosmtpd inbound listener (delivering to local
mailboxes and waking Ping via the shared notification bus), and a periodic
outbound-relay worker (smarthost), plus a periodic sweep of idle EWS notification
subscriptions.
"""

from __future__ import annotations

import asyncio
import logging
import socket
import ssl
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING

from aiohttp import web
from aiosmtpd.smtp import SMTP, AuthResult

from . import logfilters
from .adminops import deployment, selfrestart
from .adminops import dkim as _dkim_module
from .adminops.dkim import DkimRegistry, load_signer
from .adminops.domains import sync_from_config as sync_domains
from .adminops.settings import config_from_database
from .authlimit import AuthRateLimiter
from .autodiscover import add_autodiscover_routes
from .config import Config
from .eas.auth import AuthCache
from .eas.notify import NotificationBus
from .eas.transport import build_eas_app
from .ews.operations.notification import subscription_prune_loop
from .ews.transport import add_ews_routes
from .httpguard import HttpAuthGuard
from .rspamd import RspamdClient
from .smtp.auth import SmtpAuthenticator
from .smtp.datastage import MX_DATA_SIZE_LIMIT, DataStageSMTP
from .smtp.diagnostics import SMTP_IDENT, ThreadedAuthSMTP
from .smtp.inbound import InboundHandler
from .smtp.limits import GuardedSMTP, SmtpGuard
from .smtp.msa import ImplicitTLSListener, MsaHandler, submission_smtp_factory
from .smtp.outbound import (
    DkimSigner,
    OutboundRelay,
    direct_mx_sender,
    make_domain_dkim_signer,
    smarthost_sender,
)
from .store import (
    audit_folder_sets,
    create_db_engine,
    create_read_only_engine,
    create_read_session_factory,
    create_session_factory,
    session_scope,
    upgrade_mailboxes,
)
from .store.garbage import reclaim_at_startup
from .store.schema import ensure_schema_for
from .tlsreload import make_cert_watcher
from .trafficcapture import install_capture

if TYPE_CHECKING:
    from sqlalchemy.orm import Session, sessionmaker

#: Every runtime message of the server goes through this logger (never ``print``: under systemd
#: stdout is block-buffered, so a printed line reaches the journal late and stamped with the flush
#: time). The literal name keeps it inside the configured ``pyexchangeserver`` namespace also when
#: this module runs as ``__main__``.
logger = logging.getLogger("pyexchangeserver")

RELAY_INTERVAL = 15.0

#: How long aiohttp waits for in-flight HTTP handlers on shutdown (SIGTERM) before
#: cancelling them. The long-polls (EAS Ping, EWS GetStreamingEvents) are released by
#: the apps' ``on_shutdown`` hooks, so what remains is ordinary requests finishing. The
#: aiohttp default of 60 s applies twice (graceful wait, then cancel) -- longer than
#: systemd's 90 s ``TimeoutStopSec`` -- so a stuck handler turned every restart into a
#: SIGKILL and 502s for the clients.
HTTP_SHUTDOWN_TIMEOUT = 10.0


def _configure_logging(config: Config) -> None:
    """Root logger at WARNING; the project's own namespace at the configured level.

    aiosmtpd logs EVERY SMTP command and response at INFO (``sanitized_log(
    log.info, ...)`` and ``log.info('%r >> %r', ...)`` in its ``_handle_client``).
    On a public port-25 listener under constant scanner traffic, raising the
    root logger to INFO would bury everything useful. So only the
    ``pyexchangeserver`` namespace (auth outcomes, accepted messages, aborted
    handshakes) is raised; libraries stay at WARNING. Output goes to stderr,
    which systemd/journald captures; the timestamp keeps lines self-describing
    off-journal too.
    """
    logging.basicConfig(
        level=logging.WARNING,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    logging.getLogger("pyexchangeserver").setLevel(config.log_level)
    logfilters.install()  # a scanner's malformed request is one INFO line, not an ERROR traceback
    if config.log_level_invalid is not None:
        logging.getLogger("pyexchangeserver").warning(
            "unrecognised PYEXCHANGE_LOG_LEVEL %r; falling back to INFO", config.log_level_invalid
        )
    if config.http_max_body_invalid:
        logging.getLogger("pyexchangeserver").warning(
            "invalid PYEXCHANGE_HTTP_MAX_BODY_BYTES; using the default (%d)",
            config.http_max_body_bytes,
        )
    if config.header_limits_invalid:
        logging.getLogger("pyexchangeserver").warning(
            "invalid %s; using the default message limit(s) (header block %d bytes, field %d "
            "bytes, %d fields, %d MIME entities)",
            ", ".join(f"PYEXCHANGE_{n}" for n in config.header_limits_invalid),
            config.max_header_bytes,
            config.max_header_field_bytes,
            config.max_header_fields,
            config.max_mime_parts,
        )
    if config.auth_limit_invalid:
        logging.getLogger("pyexchangeserver").warning(
            "invalid %s; using the default auth rate-limit value(s)",
            ", ".join(f"PYEXCHANGE_{n}" for n in config.auth_limit_invalid),
        )
    if config.trusted_proxies_ignored:
        logging.getLogger("pyexchangeserver").warning(
            "PYEXCHANGE_TRUSTED_PROXIES entries that are not an IP address or CIDR are ignored: %s",
            ", ".join(config.trusted_proxies_ignored),
        )
    if config.capture_mailboxes_ignored:
        logging.getLogger("pyexchangeserver").warning(
            "PYEXCHANGE_CAPTURE_MAILBOXES entries without an '@' are ignored: %s",
            ", ".join(config.capture_mailboxes_ignored),
        )
    if config.smtp_limit_exempt_ignored:
        logging.getLogger("pyexchangeserver").warning(
            "PYEXCHANGE_SMTP_LIMIT_EXEMPT entries that are not an IP address or CIDR are "
            "ignored: %s",
            ", ".join(config.smtp_limit_exempt_ignored),
        )
    if config.dkim_keys_invalid:
        logging.getLogger("pyexchangeserver").warning(
            "PYEXCHANGE_DKIM_KEYS entries ignored (need domain:selector:key-path, each domain "
            "once and not the primary DKIM_DOMAIN): %s",
            ", ".join(config.dkim_keys_invalid),
        )
    if config.forwarder_providers_ignored:
        logging.getLogger("pyexchangeserver").warning(
            "PYEXCHANGE_FORWARDER_PROVIDERS entries ignored (need domain=authserv-id): %s",
            ", ".join(config.forwarder_providers_ignored),
        )
    if config.tls_reload_invalid:
        logging.getLogger("pyexchangeserver").warning(
            "invalid PYEXCHANGE_TLS_RELOAD_INTERVAL; using the default (%g s)",
            config.tls_reload_interval,
        )
    if config.hardening_invalid:
        logging.getLogger("pyexchangeserver").warning(
            "invalid %s; the default is used for each (mail front-door hardening settings)",
            ", ".join(f"PYEXCHANGE_{n}" for n in config.hardening_invalid),
        )
    if config.web_invalid:
        logging.getLogger("pyexchangeserver").warning(
            "invalid %s; the default is used for each (web UI settings; an invalid WEB_PORT "
            "leaves the web UI off, an invalid WEB_REQUIRE_TOTP requires two-step sign-in, an "
            "invalid WEB_DEV is off)",
            ", ".join(f"PYEXCHANGE_{n}" for n in config.web_invalid),
        )
    if config.rspamd_invalid:
        logging.getLogger("pyexchangeserver").warning(
            "invalid %s; an invalid URL leaves that setting unset (RSPAMD_URL: content spam "
            "filtering off) and an invalid timeout uses the default (%gs)",
            ", ".join(f"PYEXCHANGE_{n}" for n in config.rspamd_invalid),
            config.rspamd_timeout,
        )


def _ssl_context(config: Config) -> ssl.SSLContext | None:
    if config.tls_cert and config.tls_key:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(config.tls_cert, config.tls_key)
        return ctx
    return None


def _primary_mail_host(factory: sessionmaker[Session]) -> str | None:
    """The mail host of the primary domain: where Autodiscover sends every client (the address is
    published once, at that name); ``None`` before the first domain exists (the request's Host)."""
    from .store.models import MailDomain

    with session_scope(factory) as session:
        host = session.query(MailDomain.mail_host).filter(MailDomain.is_primary.is_(True)).scalar()
    return (host or "").strip().rstrip(".").lower() or None


def _mail_domain_names(factory: sessionmaker[Session]) -> list[str]:
    """The names of the mail domains (the certificate carries an autodiscover name for each)."""
    from .store.models import MailDomain

    with session_scope(factory) as session:
        return [name for (name,) in session.query(MailDomain.name).all()]


def _inbound_smtp_factory(
    handler: InboundHandler,
    tls_context: ssl.SSLContext | None,
    authenticator: Callable[..., AuthResult] | None = None,
    *,
    hostname: str | None = None,
) -> Callable[[], SMTP]:
    """Protocol factory for the inbound MX listener.

    With a TLS certificate configured the listener advertises STARTTLS, but
    never requires it — [RFC 3207] §4: a publicly referenced (MX) server MUST
    NOT refuse plaintext sessions, so ``require_starttls`` stays at aiosmtpd's
    False default and TLS remains opportunistic. Without a certificate the
    listener is unchanged (no STARTTLS in the EHLO response).

    ``authenticator`` adds OPTIONAL authenticated submission ([RFC 6409] /
    [RFC 4954]) for clients that can only reach port 25 (e.g. a scan-to-email
    printer that does STARTTLS + AUTH LOGIN there). Authentication stays optional:
    ``auth_required`` is NOT set, because it would refuse ``MAIL FROM`` from every
    other mail server and break all inbound mail. ``auth_require_tls`` keeps
    aiosmtpd's True default, so AUTH is refused 538 until STARTTLS completes and
    credentials never cross the wire in clear. An unauthenticated session is
    unchanged MX; ``InboundHandler`` switches to submission semantics only for a
    session that authenticated.

    ``hostname`` is the name the greeting and the EHLO / HELO answers carry (``None``:
    aiosmtpd's own default, the machine's FQDN). The greeting's text after it is the bare
    :data:`~.smtp.diagnostics.SMTP_IDENT`, never aiosmtpd's own ``Python SMTP <version>``.

    A message is at most :data:`~.smtp.datastage.MX_DATA_SIZE_LIMIT` (32 MiB: aiosmtpd's
    ``data_size_limit``, and the ``SIZE`` the EHLO advertises), whether the session authenticated or
    not: one listener, one limit. The submission ports take 48 MiB.
    """
    if handler.guard is not None:
        smtp_class = partial(GuardedSMTP, guard=handler.guard)
    else:
        smtp_class = DataStageSMTP if authenticator is None else ThreadedAuthSMTP

    def make_protocol() -> SMTP:
        protocol = smtp_class(
            handler,
            tls_context=tls_context,
            authenticator=authenticator,
            hostname=hostname,
            ident=SMTP_IDENT,
            data_size_limit=MX_DATA_SIZE_LIMIT,
        )
        if authenticator is None:
            # aiosmtpd still accepts AUTH without an authenticator. Remove it from both the
            # command dispatcher and HELP. The EHLO hook suppresses the separate extension.
            protocol._smtp_methods.pop("AUTH", None)
        return protocol

    return make_protocol


def _load_dkim_signer(domain: str, selector: str, key_path: Path) -> DkimSigner | None:
    """One domain's signer, or ``None`` (warned about); see :func:`adminops.dkim.load_signer`."""
    return load_signer(domain, selector, key_path)


def _dkim_signer(config: Config) -> DkimSigner | None:
    """The relay's DKIM signer: the primary key (DKIM_DOMAIN/SELECTOR/KEY_PATH, all three) plus
    one key per domain in DKIM_KEYS.

    With extra keys each message is signed with the key of its RFC5322.From domain
    (:func:`make_domain_dkim_signer`) and any other domain falls back to the primary key, so DKIM
    aligns for every domain we hold a key for. Graceful degradation: a missing, unreadable, or
    unparseable key logs a WARNING (through the logger, so it reaches the journal when it
    happens) and that domain falls back to the primary key, or to unsigned relay when there is
    none — a config error must never abort startup. (Production signatures may also come from
    the smarthost, e.g. SES Easy-DKIM.)
    """
    primary: DkimSigner | None = None
    identities: list[str] = []
    if config.dkim_domain and config.dkim_selector and config.dkim_key_path:
        primary = _load_dkim_signer(config.dkim_domain, config.dkim_selector, config.dkim_key_path)
        if primary is not None:
            identities.append(
                f"{config.dkim_domain.lower().rstrip('.')}/{config.dkim_selector} (primary)"
            )
    signers: dict[str, DkimSigner] = {}
    for domain, selector, key_path in config.dkim_keys:
        signer = _load_dkim_signer(domain, selector, key_path)
        if signer is not None:
            signers[domain] = signer
            identities.append(f"{domain}/{selector}")
    # One line naming what loaded (domain/selector only -- never key material or a path), so a
    # good load is as visible in the journal as a bad one.
    logger.info("DKIM signing: %s", ", ".join(identities) if identities else "off")
    if not signers:
        return primary
    if config.dkim_domain and primary is not None:
        signers.setdefault(config.dkim_domain.lower().rstrip("."), primary)
    return make_domain_dkim_signer(signers, primary)


async def relay_loop(relay: OutboundRelay, interval: float = RELAY_INTERVAL) -> None:
    """Run the outbound relay forever: a pass every ``interval`` seconds (the backstop for retries)
    and one at once whenever a message is queued (:meth:`OutboundRelay.wake`). A failed pass is
    logged (ERROR, with the exception text and traceback) and the worker keeps going."""
    await relay.run(interval)


async def _bind_per_host[ServerT](
    label: str,
    hosts: Sequence[str],
    bind_one: Callable[[str], Awaitable[ServerT]],
) -> list[ServerT]:
    """Bind ``bind_one`` against each host in ``hosts`` independently.

    Generic over the server type (``ServerT``) purely so tests can exercise
    the partial-bind-failure logic below with a lightweight fake instead of a
    real ``asyncio.Server`` — every call site in `main` passes a
    ``bind_one`` returning a real ``asyncio.Server``, so ``ServerT`` is always
    inferred as that in production.

    ``loop.create_server``/``asyncio.start_server`` already accept a sequence
    of hosts in a single call — one socket per entry, which is how
    ``Config.smtp_host`` (see its docstring) gets real dual-stack IPv4+IPv6
    despite asyncio forcing ``IPV6_V6ONLY`` on every IPv6 socket it opens. But
    a single multi-host call is ALL-OR-NOTHING: if any one host fails to bind,
    the whole call raises and NONE of the sockets survive — including ones
    that would have bound fine. That would mean listing ``"0.0.0.0, ::"`` on a
    box with no IPv6 route loses the IPv4 socket too, which is worse than the
    single-stack behaviour this is meant to improve on.

    Binding one host per call instead means a bad host degrades to a WARNING
    (naming the host and the underlying ``OSError``) while every other host in
    the list still gets its socket. An empty result (every host failed) is
    reported here only as the absence of sockets — it is the caller's job to
    decide whether that is tolerable or must abort startup (every listener in
    `main`, via `_bind_required`, matching the pre-existing behaviour of a single
    configured host failing).
    """
    servers: list[ServerT] = []
    for host in hosts:
        try:
            servers.append(await bind_one(host))
        except OSError as exc:
            logger.warning("%s bind on %s failed (%s).", label, host, exc)
    return servers


async def _bind_required[ServerT](
    label: str,
    hosts: Sequence[str],
    bind_one: Callable[[str], Awaitable[ServerT]],
) -> list[ServerT]:
    """`_bind_per_host`, but for a MANDATORY listener: raises if not even one of
    ``hosts`` bound.

    Partial success (e.g. IPv4 bound, IPv6 unavailable on this box) still only
    warns and returns the survivors — see `_bind_per_host`. But a listener with
    ZERO surviving sockets is silently not listening at all, which for the
    SMTP/MSA listeners in `main` is strictly worse than the pre-existing
    single-host behaviour (where the one bind failure raised and aborted
    startup loudly).
    """
    servers = await _bind_per_host(label, hosts, bind_one)
    if not servers:
        raise RuntimeError(f"{label}: could not bind any of {list(hosts)!r}")
    return servers


WEB_RUNNER_KEY = web.AppKey("web_runner", web.AppRunner)


def _attach_web_listener(
    app: web.Application,
    web_app: web.Application,
    config: Config,
    ssl_ctx: ssl.SSLContext | None,
) -> None:
    """Serve ``web_app`` (the web UI) on its own port from inside ``app``'s lifecycle.

    * ``on_startup``: an :class:`~aiohttp.web.AppRunner` with the same short shutdown timeout as
      the main listener (the aiohttp default of 60 s would overrun systemd's stop timeout, see
      :data:`HTTP_SHUTDOWN_TIMEOUT`) and one :class:`~aiohttp.web.TCPSite` per host. A bind
      failure raises and aborts startup, like the SMTP binds. Appended after the SMTP hook, so
      it binds last.
    * ``on_shutdown``: the web listener closes and the web app's own shutdown hooks run (live
      streams end) BEFORE the main app's drain of in-flight EAS/EWS requests waits on anything.
    * ``on_cleanup``: the runner finishes (waits briefly for in-flight handlers, then the web
      app's cleanup, which stops its database threads).

    ``config.web_port`` must be set.
    """
    port = config.web_port
    assert port is not None

    async def on_startup(_app: web.Application) -> None:
        runner = web.AppRunner(
            web_app,
            shutdown_timeout=HTTP_SHUTDOWN_TIMEOUT,
            access_log=None,  # our own access log is the one line per request (accesslog.py)
        )
        await runner.setup()
        _app[WEB_RUNNER_KEY] = runner  # now cleanup can finish it, whatever happens below
        for host in config.web_host:
            await web.TCPSite(runner, host, port, ssl_context=ssl_ctx).start()

    async def on_shutdown(_app: web.Application) -> None:
        runner = _app.get(WEB_RUNNER_KEY)
        if runner is None:
            return
        for site in list(runner.sites):
            await site.stop()
        await runner.shutdown()

    async def on_cleanup(_app: web.Application) -> None:
        runner = _app.get(WEB_RUNNER_KEY)
        if runner is not None:
            await runner.cleanup()

    app.on_startup.append(on_startup)
    app.on_shutdown.append(on_shutdown)
    app.on_cleanup.append(on_cleanup)


def main(argv: Sequence[str] | None = None) -> int:
    # The environment alone gives the database URL; the settings the admin panel stored there are
    # an overlay under the env file. An empty or missing table changes nothing.
    bootstrap = Config.from_env()
    deployment.configure(bootstrap)
    # A restart the admin panel asked for without the helper (selfrestart.py): a start
    # that follows one that never opened its listeners puts the old settings back BEFORE they are
    # read.
    started = selfrestart.StartOutcome("none")
    if bootstrap.self_restart and bootstrap.state_dir is not None:
        started = selfrestart.on_start(
            bootstrap.state_dir, lambda: selfrestart.revert_from_database(bootstrap)
        )
    config = config_from_database(bootstrap)
    deployment.configure(config)
    _configure_logging(config)
    if started.kind != "none":
        logger.warning("settings restart: %s (%s)", started.kind, started.message)
    web_errors = config.web_startup_errors()
    if web_errors:
        for message in web_errors:
            logger.error("refusing to start: %s", message)
        raise SystemExit(2)
    # Every committed admin audit row's id and hash also go to the root helper, where the
    # database cannot reach them. Best effort: a missing helper only means no anchors.
    from .adminops import anchor as audit_anchor
    from .adminops import pushhook

    audit_anchor.install()
    # What the admins are told of in their Inboxes goes to the administrator's phone too, where
    # alerts are set up: also with the web UI off, for a mail program can add a rule that forwards.
    pushhook.install(config)
    engine = create_db_engine(config.database_url)
    ensure_schema_for(engine, config.migrations_dir)
    factory = create_session_factory(engine)
    # First run: only with PYEXCHANGE_SETUP_PORT set, no user and setup_complete
    # unset. Then ONLY the setup wizard runs; with the port unset this line changes nothing.
    from .setup.state import setup_wanted

    if setup_wanted(config, factory):
        from .setup.runner import run_setup

        return run_setup(replace(config, http_host=config.setup_host), factory)
    listener_errors = config.listener_startup_errors()
    if listener_errors:
        for message in listener_errors:
            logger.error("refusing to start: %s", message)
        raise SystemExit(2)
    # A row of mail_domain for every domain in use (idempotent; the env DKIM settings only seed it).
    with session_scope(factory) as domain_session:
        sync_domains(domain_session, config)
    # The relay's signers follow the mail_domain rows (reload() after a key change: no restart).
    dkim_registry = DkimRegistry(factory, config)
    dkim_registry.reload()
    _dkim_module.ACTIVE = dkim_registry  # pages that change a key make it live (no restart)
    # Mailboxes made before the non-IPM mailbox root existed get it (and the Finder and the IPM
    # root move under it), and every mailbox gets the standard folders it lacks (Journal, Sync
    # Issues, Recoverable Items), before anything serves them. Idempotent: a no-op on an upgraded
    # database.
    upgrade_mailboxes(factory)
    # ...then say so, loudly, about any mailbox whose default folders are damaged (a lost Inbox
    # makes inbound mail fail silently): one ERROR line per such mailbox, nothing otherwise.
    audit_folder_sets(factory)
    # The blobs nothing refers to (a message a crash or a stop deleted before its pass ran) are
    # deleted before the server takes mail, for at most half a minute: the
    # relay's loop reclaims the rest. A failure is logged, never a reason not to start.
    reclaim_at_startup(factory)
    bus = NotificationBus()
    # ONE failure limiter for every credential-accepting surface: SMTP and MSA (their
    # listeners are bound in `on_startup` below) and, behind the trusted reverse proxy,
    # EAS / EWS / Autodiscover -- so switching protocol never yields a fresh budget.
    # The HTTP guard also keys standalone TLS listeners on the socket peer.
    auth_limiter = AuthRateLimiter.from_config(config)
    guard = HttpAuthGuard.from_config(config, auth_limiter)
    if guard.enabled:
        logging.getLogger("pyexchangeserver").info(
            "EAS/EWS/Autodiscover client IPs %s (auth-failure limiting %s)",
            "are the socket's peer"
            if config.direct_client_ip
            else "derived behind trusted proxies " + ", ".join(config.trusted_proxies),
            "on" if config.auth_limit_enabled else "off: PYEXCHANGE_AUTH_LIMIT",
        )
    # rspamd content spam filtering: ONE client shared by the inbound SMTP handler (scoring) and
    # the EAS / EWS move handlers (learning), so its failure-warning rate limit is shared too.
    # `None` -- PYEXCHANGE_RSPAMD_URL empty, the default -- switches every use of it off.
    rspamd = RspamdClient.from_config(config)
    if rspamd is not None:
        logging.getLogger("pyexchangeserver").info(
            "rspamd content spam filtering on: scoring via %s, learning via %s "
            "(timeout %gs, controller password %s)",
            config.rspamd_url,
            rspamd.controller_url,
            config.rspamd_timeout,
            "set" if config.rspamd_password else "NOT set: learning will be refused",
        )
        logging.getLogger("pyexchangeserver").info(
            "greylisting %s (rspamd soft reject / greylist -> 451 4.7.1; same message accepted "
            "%gs after the first deferral)",
            "on" if config.greylist_enabled else "OFF: PYEXCHANGE_GREYLIST=0",
            config.greylist_min_wait,
        )
    # Connection / message rate limits for port 25 and the submission ports;
    # `None` when PYEXCHANGE_SMTP_LIMITS=0.
    smtp_guard = SmtpGuard.from_config(config)
    if smtp_guard is not None:
        limits = smtp_guard.limits
        logging.getLogger("pyexchangeserver").info(
            "SMTP rate limits on: %d connections and %d new per minute per client, %d messages per "
            "connection, %d recipients per message, %d messages per hour (accounts: %d / %d); "
            "never for loopback, this host or %s",
            limits.max_connections,
            limits.connections_per_minute,
            limits.messages_per_connection,
            limits.recipients_per_message,
            limits.messages_per_hour,
            limits.auth_messages_per_hour,
            limits.auth_recipients_per_message,
            ", ".join(limits.exempt) or "(no configured exemptions)",
        )
    else:
        logging.getLogger("pyexchangeserver").info("SMTP rate limits OFF: PYEXCHANGE_SMTP_LIMITS=0")
    # ONE read-only engine, for everything that only reads: the sign-in check of every EAS request
    # and a send's look-up before it prepares its message (the SMTP submission handlers
    # look their submitter up through it too), the outbound relay's reading of its queue and of the
    # original of a bounce, and the web UI. Its transactions never ask for the write lock (a
    # deferred BEGIN, PRAGMA query_only), so a long send, a sync or a web save no longer makes
    # every other request wait for it. Made after the schema: it never creates or alters anything.
    read_engine = create_read_only_engine(config.database_url)
    read_factory = create_read_session_factory(read_engine)
    app = build_eas_app(
        factory,
        read_factory=read_factory,
        bus=bus,
        max_body_bytes=config.http_max_body_bytes,
        guard=guard,
        rspamd=rspamd,
        header_limits=config.header_limits,
    )
    add_autodiscover_routes(app, factory, guard=guard, external_host=_primary_mail_host(factory))
    add_ews_routes(
        app, factory, read_factory=read_factory, config=config, guard=guard, rspamd=rspamd
    )
    install_capture(app, config)

    async def on_startup(_app: web.Application) -> None:
        loop = asyncio.get_running_loop()
        handler = InboundHandler(
            factory,
            bus=bus,
            config=config,
            rspamd=rspamd,
            guard=smtp_guard,
            read_factory=read_factory,
        )
        # ONE verified-credential cache shared by the port-25 optional-AUTH
        # listener and the MSA listeners below. Every sign-in check here only reads (the port-25
        # authenticator below, the MSA's own, and both handlers' MAIL FROM gate), so they go
        # through the read-only engine and never ask for the write lock.
        smtp_auth_cache = AuthCache()
        mx_authenticator = None
        if config.smtp_mx_auth and ssl_ctx is not None:
            mx_authenticator = SmtpAuthenticator(
                read_factory, auth_cache=smtp_auth_cache, limiter=auth_limiter
            )
        # Each `*_host` is a tuple (see `Config.smtp_host`) bound one host at a
        # time via `_bind_per_host` so a single unavailable host (e.g. no IPv6
        # route on this box) degrades to a WARNING instead of taking the whole
        # listener — and therefore inbound mail/submission entirely — down.
        # These listeners are mandatory, so a
        # TOTAL failure across every configured host still raises, matching the
        # pre-existing behaviour of a single configured host failing to bind.
        #
        # The greeting and EHLO of all three SMTP listeners (25, 587, 465) name this server by the
        # public host name `config.helo_name`, the name outbound mail says EHLO with, followed by a
        # bare ESMTP: neither the machine's own name nor the SMTP library and its version. Unset
        # (tests, development): aiosmtpd's own default, the machine's FQDN.
        smtp_servers = await _bind_required(
            f"SMTP :{config.smtp_port}",
            config.smtp_host,
            lambda host: loop.create_server(
                _inbound_smtp_factory(
                    handler,
                    ssl_ctx,
                    mx_authenticator,
                    hostname=config.helo_name,
                ),
                host=host,
                port=config.smtp_port,
            ),
        )
        _app["smtp_servers"] = smtp_servers
        if ssl_ctx is not None:
            # Authenticated submission (MSA, RFC 6409): the port standard mail clients
            # send through. Bound only with a TLS cert — AUTH-over-TLS is the whole
            # point. STARTTLS on the submission port (587 role); implicit TLS on
            # the smtps port (465 role), where the socket carries TLS so the
            # SMTP() is built WITHOUT tls_context; it is told the socket is TLS.
            # That port is bound as plain TCP and each connection is upgraded by
            # `ImplicitTLSListener` (no `ssl=`): the connection guard and the cap
            # and timeout on handshakes run before any TLS state is allocated.
            msa = MsaHandler(
                factory,
                auth_cache=smtp_auth_cache,
                limiter=auth_limiter,
                header_limits=config.header_limits,
                guard=smtp_guard,
                read_factory=read_factory,
            )
            # A narrowed local: the `lambda host: ...` closures below capture
            # `ssl_ctx` from this scope, and static narrowing from `if ssl_ctx
            # is not None` above does not carry through a closure — the
            # non-Optional `submission_smtp_factory(handler, tls_context:
            # ssl.SSLContext)` needs a name the type checker can see is never
            # None at every call site, not just here.
            tls_ctx: ssl.SSLContext = ssl_ctx
            msa_submission_servers = await _bind_required(
                f"MSA submission :{config.msa_submission_port}",
                config.msa_host,
                lambda host: loop.create_server(
                    submission_smtp_factory(msa, tls_ctx, hostname=config.helo_name),
                    host=host,
                    port=config.msa_submission_port,
                ),
            )
            _app["msa_submission_servers"] = msa_submission_servers
            # ONE listener for every host the port is bound on: its cap on handshakes in
            # progress is process-wide. It holds `tls_ctx`, the very context the certificate
            # reload (`tlsreload`) renews, so new 465 handshakes get a renewed certificate.
            smtps_listener = ImplicitTLSListener(msa, tls_ctx, hostname=config.helo_name)
            msa_smtps_servers = await _bind_required(
                f"MSA SMTPS :{config.msa_smtps_port}",
                config.msa_host,
                lambda host: loop.create_server(
                    smtps_listener,
                    host=host,
                    port=config.msa_smtps_port,
                ),
            )
            _app["msa_smtps_servers"] = msa_smtps_servers
        # The relay worker ALWAYS starts (previously nested under `if
        # config.smarthost:`, which meant mail simply queued forever with no
        # smarthost configured). A configured smarthost wins; otherwise fall
        # back to delivering direct-to-MX.
        if config.smarthost:
            host, _, port = config.smarthost.partition(":")
            # start_tls=True stays smarthost_sender's hardcoded default (no config
            # knob); aiosmtplib needs use_tls, not start_tls, if an implicit-TLS
            # port (e.g. SES :465) is ever wanted.
            sender = smarthost_sender(
                host,
                int(port or "587"),
                username=config.smarthost_user,
                password=config.smarthost_password,
                local_hostname=config.helo_name,
            )
        else:
            if not config.helo_name:
                logger.warning(
                    "PYEXCHANGE_HELO_NAME unset; direct-MX will EHLO as "
                    "socket.getfqdn() (likely wrong on this box — set "
                    "PYEXCHANGE_HELO_NAME=mail.<yourdomain>)."
                )
            # port 25, opportunistic (unverified) STARTTLS — see direct_mx_sender.
            sender = direct_mx_sender(
                helo_name=config.helo_name, source_ip=config.outbound_source_ip
            )
        # The shared bus is threaded in so a generated NDR ([RFC 3464])
        # wakes the sender's waiting Ping like any inbound delivery.
        # ``config`` is what the relay needs to compose a rule's redirect that no delivery composed
        # (its ARC seal).
        relay = OutboundRelay(
            factory,
            sender,
            dkim_signer=dkim_registry.signer,
            bus=bus,
            read_factory=read_factory,
            config=config,
        )

        _app["relay_task"] = asyncio.create_task(relay_loop(relay))
        if cert_watcher is not None:
            _app["tls_reload_task"] = asyncio.create_task(cert_watcher.run())
        # EWS notification subscriptions are otherwise never deleted: sweep the idle
        # ones now (clearing any backlog) and then every few minutes.
        _app["subscription_prune_task"] = asyncio.create_task(subscription_prune_loop(factory))
        if config.self_restart:
            # The restart a settings apply asked for is confirmed once the listeners accept
            # connections; a start that dies first is reverted by the next one (selfrestart.py).
            _app["restart_confirm_task"] = asyncio.create_task(
                selfrestart.confirm_when_listening(config)
            )

    async def on_cleanup(_app: web.Application) -> None:
        # Each key now holds a LIST of servers (one per bound host — see
        # `_bind_per_host`), not a single `asyncio.Server`.
        for key in (
            "smtp_servers",
            "msa_submission_servers",
            "msa_smtps_servers",
        ):
            for server in _app.get(key, []):
                server.close()
        for task_key in (
            "relay_task",
            "subscription_prune_task",
            "tls_reload_task",
            "restart_confirm_task",
        ):
            task = _app.get(task_key)
            if task is not None:
                task.cancel()

    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)

    ssl_ctx = _ssl_context(config)
    direct_web_app: web.Application | None = None
    if config.web_port is not None or config.direct_tls:
        # Imported only now: with the web UI off no web code is even loaded.
        from .web import build_web_app

        web_app = build_web_app(
            factory,
            read_factory,
            bus=bus,
            guard=guard,
            rspamd=rspamd,
            config=config,
        )
        if config.direct_tls:
            direct_web_app = web_app  # served on the one 443 listener (direct.py), not its own
        else:
            _attach_web_listener(app, web_app, config, ssl_ctx)

    async def dispose_read_engine(_app: web.Application) -> None:
        read_engine.dispose()

    # After the web listener's own cleanup (registered above): the web finishes before the engine
    # it reads through is let go.
    app.on_cleanup.append(dispose_read_engine)
    # Built right after the context so its baseline is what was just loaded.
    cert_watcher = make_cert_watcher(ssl_ctx, config)
    scheme = "https" if ssl_ctx else "http"
    if ssl_ctx is None:
        logger.warning("no TLS cert configured; Apple clients require HTTPS.")
    msa_note = f", MSA :{config.msa_submission_port} + :{config.msa_smtps_port}" if ssl_ctx else ""
    if config.smarthost:
        outbound_note = f"outbound: smarthost {config.smarthost}"
    else:
        outbound_note = f"outbound: direct-to-MX (HELO {config.helo_name or socket.getfqdn()})"
    http_hosts_note = ",".join(config.http_host)
    logger.info(
        "pyexchangeserver: EAS %s://%s:%d, SMTP :%d%s, %s",
        scheme,
        http_hosts_note,
        config.http_port,
        config.smtp_port,
        msa_note,
        outbound_note,
    )
    if config.direct_tls:
        pass  # said below, with the direct listeners
    elif config.web_port is not None:
        logger.info(
            "web UI on: %s://%s:%d, origin %s",
            scheme,
            ",".join(config.web_host),
            config.web_port,
            config.web_origin,
        )
    else:
        logger.info("web UI off (PYEXCHANGE_WEB_PORT unset)")
    # aiohttp's `web.run_app`/`AppRunner` natively accept `host` as an iterable
    # of strings — it opens one `TCPSite` (one `loop.create_server` call) per
    # host, same "one socket per host" shape `_bind_per_host` uses above, so
    # `config.http_host` (a tuple) needs no
    # extra plumbing here to get dual-stack. What aiohttp does NOT do is
    # tolerate a partial failure: `_run_app` starts each `TCPSite` in a plain
    # loop with no per-site try/except, so one bad host raises and aborts
    # startup for ALL of them — there is no built-in equivalent of
    # `_bind_per_host`'s "log a WARNING and keep the rest" here short of
    # bypassing `web.run_app` for a hand-rolled `AppRunner`/`TCPSite` loop.
    # That is judged out of scope for this fix: HTTP_HOST binds a
    # non-privileged port (8443) that isn't the port the production dual-stack
    # defect (inbound SMTP refusing IPv6) actually lives on, and a single bad
    # host was already fatal here before multi-host support existed.
    if direct_web_app is not None and ssl_ctx is not None and config.direct_web_host:
        # Direct mode: one 443 listener for both apps by Host, port 80 for ACME.
        from .adminops.acme import ChallengeResponder
        from .certrenewal import renewal_for
        from .direct import ACME_RESPONDER_KEY, serve_direct

        responder = ChallengeResponder()
        app[ACME_RESPONDER_KEY] = responder
        # The daily renewal: the same responder the port-80 listener answers from, and
        # the watcher built above, which loads the renewed files into the live context.
        renewal = renewal_for(
            config, responder, cert_watcher, domains=lambda: _mail_domain_names(factory)
        )
        if renewal is not None:
            logger.info("TLS certificate: checked daily, renewed with 30 days left")
        logger.info(
            "direct mode: https :%d (web UI for Host %s), http :%d (ACME, redirect)",
            config.direct_https_port,
            config.direct_web_host,
            config.direct_http_port,
        )
        asyncio.run(
            serve_direct(
                app,
                direct_web_app,
                web_host=config.direct_web_host,
                hosts=config.http_host,
                https_port=config.direct_https_port,
                http_port=config.direct_http_port,
                ssl_context=ssl_ctx,
                responder=responder,
                shutdown_timeout=HTTP_SHUTDOWN_TIMEOUT,
                max_connections=config.http_max_connections,
                max_per_address=config.http_max_connections_per_address,
                background=[renewal.run] if renewal is not None else [],
            )
        )
        return 0
    web.run_app(
        app,
        host=config.http_host,
        port=config.http_port,
        ssl_context=ssl_ctx,
        print=None,
        shutdown_timeout=HTTP_SHUTDOWN_TIMEOUT,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
