"""Runtime configuration.

Loaded from environment variables (prefix ``PYEXCHANGE_``) with sensible
defaults for local development. Kept deliberately dependency-free — a plain
dataclass, no settings framework — so it stays easy to reason about.
"""

from __future__ import annotations

import ipaddress
import math
import os
from collections.abc import Mapping
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from pathlib import Path
from urllib.parse import urlsplit

from .content.headerguard import (
    DEFAULT_MAX_HEADER_BYTES,
    DEFAULT_MAX_HEADER_FIELD_BYTES,
    DEFAULT_MAX_HEADER_FIELDS,
    DEFAULT_MAX_MIME_PARTS,
    HeaderLimits,
)
from .mailaddr import domain_a_label

ENV_PREFIX = "PYEXCHANGE_"

# Default HTTP request-body cap for the EAS/EWS/Autodiscover app: 64 MiB, i.e.
# headroom for a 32 MiB SMTP message base64-inflated (x4/3) inside an EWS SOAP
# CreateItem. aiohttp's own default is 1 MiB, which 413s any phone photo or
# Mac attachment. Lives at module level so the standalone app builders can
# default to it without a `Config` in hand.
DEFAULT_HTTP_MAX_BODY_BYTES = 64 * 1024 * 1024
#: Seconds between the web UI's keep-warm reads when `PYEXCHANGE_WEB_WARM_INTERVAL` is unset (see
#: `web/core/warm.py`; the number is why: docs/decisions.md PD-11).
DEFAULT_WEB_WARM_INTERVAL = 60


#: The settings the admin panel keeps in the database (``server_setting``), keyed by the env name
#: without the prefix, while :meth:`Config.from_env` builds a config. ``None``
#: outside such a call, which is every call that gives no overlay.
_OVERLAY: ContextVar[Mapping[str, str] | None] = ContextVar("pyexchange_overlay", default=None)


def _env(name: str, default: str) -> str:
    """The environment first (the env file wins), then the overlay, then the default."""
    key = ENV_PREFIX + name
    if key in os.environ:
        return os.environ[key]
    overlay = _OVERLAY.get()
    if overlay is not None and name in overlay:
        return overlay[name]
    return default


def parse_dkim_keys(
    value: str, primary_domain: str | None = None
) -> tuple[tuple[tuple[str, str, Path], ...], tuple[str, ...]]:
    """Parse ``PYEXCHANGE_DKIM_KEYS``: comma-separated ``domain:selector:key-path`` entries.

    Returns ``(keys, invalid)``. The key path is everything after the second colon, so a path may
    itself contain ``:``. Domains are lower-cased and a trailing dot dropped; a domain listed twice
    (or equal to the primary ``DKIM_DOMAIN``) keeps its first key and the repeat is reported as
    invalid. ``invalid`` holds the offending entry's domain part (never a key's contents).
    """
    keys: list[tuple[str, str, Path]] = []
    invalid: list[str] = []
    seen = {primary_domain.lower().rstrip(".")} if primary_domain else set()
    for raw in value.split(","):
        entry = raw.strip()
        if not entry:
            continue
        domain, _, rest = entry.partition(":")
        selector, _, path = rest.partition(":")
        domain = domain.strip().lower().rstrip(".")
        selector = selector.strip()
        path = path.strip()
        if (
            not domain
            or not selector
            or not path
            or "@" in domain
            or any(c.isspace() for c in domain + selector)
            or domain in seen
        ):
            invalid.append(domain or entry[:40])
            continue
        seen.add(domain)
        keys.append((domain, selector, Path(path)))
    return tuple(keys), tuple(invalid)


def _parse_hosts(value: str) -> tuple[str, ...]:
    """Parse a comma-separated host list for a listener's ``*_HOST`` setting.

    Whitespace around each entry is stripped and empty entries (a trailing
    comma, or a blank env var) are dropped, so ``"0.0.0.0"``, ``"0.0.0.0,"``
    and ``" 0.0.0.0 "`` all yield the single-host tuple ``("0.0.0.0",)``. That
    single-value case MUST keep behaving exactly as the old bare-string config
    did — every existing deployment and test uses that form.

    Multiple hosts (e.g. ``"0.0.0.0, ::"``) exist to work around asyncio, not
    as a general convenience. ``loop.create_server``/``asyncio.start_server``
    open ONE SOCKET PER HOST when given a sequence, and that is the only way
    to get real dual-stack IPv4+IPv6 under asyncio — binding the IPv6
    wildcard ``::`` alone does NOT also serve IPv4 the way it can on other
    stacks, because asyncio forces ``IPV6_V6ONLY`` on unconditionally for
    every ``AF_INET6`` socket it creates. See CPython's
    ``asyncio/base_events.py`` (line 1557 as of 3.12)::

        socket.IPV6_V6ONLY,
        True)

    So the OS-level ``net.ipv6.bindv6only=0`` sysctl some admins rely on for
    dual-stack has no effect here: binding ``::`` yields an IPv6-ONLY socket
    regardless. The only way to serve both families from one listener is two
    sockets — one bound to an IPv4 address (or ``0.0.0.0``) and one bound to
    ``::`` (or a specific IPv6 address). Do not "simplify" a two-entry host
    list back down to a bare ``::`` — that silently drops IPv4 again (this is
    exactly the production bug this parsing exists to fix: `mail.<domain>`
    published an AAAA record while the listener stayed IPv4-only, so any
    sending MTA that preferred IPv6 got `connection refused` on the address
    the MX record advertised).
    """
    return tuple(h.strip() for h in value.split(",") if h.strip())


_TRUE = ("1", "true", "yes", "on")
_FALSE = ("0", "false", "no", "off")


def _parse_bool(value: str, default: bool) -> tuple[bool, bool]:
    """``(value, valid)`` for an on/off switch; unrecognised -> ``(default, False)``."""
    v = value.strip().lower()
    if v in _TRUE:
        return True, True
    if v in _FALSE:
        return False, True
    return default, False


def _parse_pos_int(value: str, default: int) -> tuple[int, bool]:
    """``(value, valid)`` for a positive integer; anything else -> ``(default, False)``."""
    try:
        n = int(value.strip())
    except ValueError:
        return default, False
    return (n, True) if n > 0 else (default, False)


def _parse_nonneg_int(value: str, default: int) -> tuple[int, bool]:
    """``(value, valid)`` for an integer that may be 0; anything else -> ``(default, False)``."""
    try:
        n = int(value.strip())
    except ValueError:
        return default, False
    return (n, True) if n >= 0 else (default, False)


def _parse_pos_seconds(value: str, default: float) -> tuple[float, bool]:
    """``(value, valid)`` for a positive, finite number of seconds; else ``(default, False)``."""
    try:
        n = float(value.strip())
    except ValueError:
        return default, False
    return (n, True) if math.isfinite(n) and n > 0 else (default, False)


def _parse_http_url(value: str) -> tuple[str | None, bool]:
    """``(url, valid)`` for an ``http(s)://host[:port][/path]`` base URL.

    Empty means "not configured" and is valid (``(None, True)``). A value that is not an
    http(s) URL with a host is dropped (``(None, False)``) so the feature stays off and the
    caller can warn at startup, rather than crash on, or half-use, a typo. A trailing ``/`` is
    removed so callers can append ``/checkv2`` and the like.
    """
    text = value.strip()
    if not text:
        return None, True
    try:
        parts = urlsplit(text)
        ok = parts.scheme in ("http", "https") and bool(parts.hostname)
        ok = ok and not (parts.query or parts.fragment or parts.username or parts.password)
        parts.port  # noqa: B018 - raises ValueError on a malformed port
    except ValueError:
        return None, False
    return (text.rstrip("/"), True) if ok else (None, False)


def _parse_port(value: str) -> tuple[int | None, bool]:
    """``(port, valid)`` for an optional TCP port: empty -> ``(None, True)`` (the feature is off);
    anything that is not 1..65535 -> ``(None, False)``."""
    text = value.strip()
    if not text:
        return None, True
    try:
        n = int(text)
    except ValueError:
        return None, False
    return (n, True) if 0 < n < 65536 else (None, False)


def _parse_origin(value: str) -> tuple[str | None, bool]:
    """``(origin, valid)`` for a web origin ``scheme://host[:port]`` as a browser serialises it
    (scheme and host lower-cased, no path, query, fragment or credentials).

    Empty is ``(None, True)`` (not set). A value that is not an http(s) origin is
    ``(None, False)``; the web UI refuses to start on it (``Config.web_startup_errors``).
    """
    text = value.strip()
    if not text:
        return None, True
    try:
        parts = urlsplit(text)
        port = parts.port
        host = parts.hostname
    except ValueError:
        return None, False
    ok = parts.scheme in ("http", "https") and bool(host)
    ok = ok and parts.path in ("", "/") and not (parts.query or parts.fragment or parts.username)
    if not ok or host is None:
        return None, False
    shown = f"[{host}]" if ":" in host else host
    default_port = 443 if parts.scheme == "https" else 80
    suffix = f":{port}" if port is not None and port != default_port else ""
    return f"{parts.scheme}://{shown}{suffix}", True


def is_loopback_host(host: str) -> bool:
    """True for ``localhost`` and any loopback IP address literal (``127.0.0.0/8``, ``::1``)."""
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


def parse_bind_address(text: str) -> str | None:
    """The address the protocol and web listeners bind in own-proxy mode, or ``None``: one IP,
    loopback, private, link-local or shared (CGNAT) -- never the wildcard and never a public
    address, because behind the proxy both listeners speak plain HTTP (TLS only once a certificate
    is configured)."""
    try:
        addr = ipaddress.ip_address(text.strip())
    except ValueError:
        return None
    if addr.is_unspecified or addr.is_multicast or addr.is_global:
        return None
    return str(addr)


def _parse_ladder(value: str, default: tuple[int, ...]) -> tuple[tuple[int, ...], bool]:
    """Comma-separated positive seconds (the escalating block durations)."""
    try:
        rungs = tuple(int(p) for p in value.split(",") if p.strip())
    except ValueError:
        return default, False
    if not rungs or any(r <= 0 for r in rungs):
        return default, False
    return rungs, True


def _parse_mailboxes(value: str) -> tuple[frozenset[str], tuple[str, ...]]:
    """``(addresses, ignored)`` for a comma-separated mailbox list.

    Entries are stripped and lower-cased (addresses compare case-insensitively, as
    everywhere else); blanks are dropped. An entry without an ``@`` can never match an
    authenticated mailbox, so it is left out of the set and named in ``ignored`` for a
    startup warning instead of silently doing nothing.
    """
    found: set[str] = set()
    ignored: list[str] = []
    for part in value.split(","):
        entry = part.strip().lower()
        if not entry:
            continue
        if "@" in entry:
            found.add(entry)
        else:
            ignored.append(entry)
    return frozenset(found), tuple(ignored)


def _parse_forwarder_providers(
    value: str,
) -> tuple[tuple[tuple[str, str], ...], tuple[str, ...]]:
    """``(pairs, ignored)`` for ``PYEXCHANGE_FORWARDER_PROVIDERS``: comma-separated
    ``domain=authserv-id``. The domain is kept as its lower-case A-label, a domain given twice
    keeps its last pair. An entry that is not that (no ``=``, an empty side, a domain that is no
    domain, an authserv-id with white space or a ``;``) is dropped and named in ``ignored`` for a
    startup warning: dropping one can only make the trusted set smaller."""
    found: dict[str, str] = {}
    ignored: list[str] = []
    for part in value.split(","):
        entry = part.strip()
        if not entry:
            continue
        domain, eq, authserv_id = (piece.strip() for piece in entry.partition("="))
        try:
            domain = domain_a_label(domain)
        except ValueError:
            domain = ""
        if (
            not eq
            or not domain
            or "@" in domain
            or not authserv_id
            or any(c.isspace() or c in ';"()' for c in authserv_id)
        ):
            ignored.append(entry)
            continue
        found[domain] = authserv_id
    return tuple(found.items()), tuple(ignored)


def _parse_networks(value: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """``(networks, ignored)`` for a comma-separated list of IPs and/or CIDRs.

    A bare address is its own single-host network (``172.17.0.1`` -> ``172.17.0.1/32``);
    a CIDR with host bits set is masked (``172.17.0.1/16`` -> ``172.17.0.0/16``). Entries
    come back as canonical ``str`` networks, deduplicated, in first-seen order. An entry
    that is neither an address nor a network is dropped and named in ``ignored`` for a
    startup warning -- dropping it can only make the trusted set smaller, which is the
    safe direction for a list of *trusted* peers.
    """
    found: list[str] = []
    ignored: list[str] = []
    for part in value.split(","):
        entry = part.strip()
        if not entry:
            continue
        try:
            net = str(ipaddress.ip_network(entry, strict=False))
        except ValueError:
            ignored.append(entry)
            continue
        if net not in found:
            found.append(net)
    return tuple(found), tuple(ignored)


def _parse_log_level(value: str) -> tuple[str, bool]:
    """Normalise ``PYEXCHANGE_LOG_LEVEL`` to a standard level name.

    Returns ``(name, valid)``. An unrecognised value never raises (a config typo
    must not stop the server booting): it yields ``("INFO", False)`` so the
    caller can warn once logging is configured.
    """
    name = value.strip().upper()
    if name in ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"):
        return name, True
    return "INFO", False


@dataclass(frozen=True, slots=True)
class Config:
    """Server configuration snapshot."""

    # Storage
    database_url: str = "sqlite+pysqlite:///pyexchange.db"
    #: The Alembic migrations directory; unset, the repository's own.
    migrations_dir: Path | None = None

    # HTTPS front door (autodiscover / EAS / EWS)
    # A tuple, not a single string, so this listener can bind BOTH an IPv4
    # and an IPv6 host in one process — see `_parse_hosts` for why a list is
    # required at all (asyncio forces IPV6_V6ONLY, so a bare "::" is
    # IPv6-only, not dual-stack). Local development stays on loopback. The
    # first-run wizard and direct HTTPS need to be reachable from outside.
    http_host: tuple[str, ...] = ("127.0.0.1",)
    http_port: int = 8443
    tls_cert: Path | None = None
    tls_key: Path | None = None
    # Seconds between checks for a renewed certificate (0 = off); see ``tlsreload``.
    tls_reload_interval: float = 3600.0
    tls_reload_invalid: bool = False
    # Request-body cap (aiohttp `client_max_size`) for the served app; requests
    # over it still get aiohttp's 413. Invalid env values fall back to the
    # default and are named in `http_max_body_invalid` (see `auth_limit_invalid`).
    http_max_body_bytes: int = DEFAULT_HTTP_MAX_BODY_BYTES
    http_max_body_invalid: bool = False
    # Open connections of the direct-mode listeners (443, 80), in all and per client address
    # (`PYEXCHANGE_HTTP_MAX_CONNECTIONS`, `PYEXCHANGE_HTTP_MAX_CONNECTIONS_PER_ADDRESS`): see
    # `pyexchangeserver.direct`.
    http_max_connections: int = 512
    http_max_connections_per_address: int = 64

    # Message header limits, enforced at every ingress -- SMTP DATA (port 25
    # and submission), EWS CreateItem, EAS SendMail/SmartReply/SmartForward -- before
    # anything parses the header. The first two are Exchange's: the whole header block (Receive
    # connector MaxHeaderSize, default 256 KB) and one header field (Exchange Online: 32 KB); they
    # hold for the header block of every part and embedded message too. A message over a limit is
    # refused (SMTP 552 5.3.4, EWS ErrorMessageSizeExceeded, ...). The same
    # ingress points refuse a message of more than `max_mime_parts` MIME entities (or nested deeper
    # than the parser goes): SMTP 554 5.6.0. Invalid env values fall back to the
    # default and are named in `header_limits_invalid`.
    max_header_bytes: int = DEFAULT_MAX_HEADER_BYTES
    max_header_field_bytes: int = DEFAULT_MAX_HEADER_FIELD_BYTES
    max_header_fields: int = DEFAULT_MAX_HEADER_FIELDS
    max_mime_parts: int = DEFAULT_MAX_MIME_PARTS
    header_limits_invalid: tuple[str, ...] = ()

    # SMTP
    # See `http_host` above / `_parse_hosts` below for why this is a tuple
    # rather than a single string: asyncio forces IPV6_V6ONLY on every IPv6
    # socket it opens, so real dual-stack needs one IPv4 socket plus one IPv6
    # socket, not a single "::" socket. This is the field that actually broke
    # in production — mail.<domain> published an AAAA record for MX purposes
    # while this stayed a single IPv4 string, so IPv6-preferring senders got
    # `connection refused` on the address the MX record advertised, causing
    # intermittent inbound mail loss.
    smtp_host: tuple[str, ...] = ("127.0.0.1",)
    smtp_port: int = 8025
    smtp_mx_auth: bool = False  # submission after STARTTLS on the inbound listener
    smarthost: str | None = None  # outbound relay "host:port"; None = no outbound yet
    # SMTP AUTH credentials for the smarthost (e.g. Amazon SES); None = no AUTH.
    smarthost_user: str | None = None
    smarthost_password: str | None = None
    # DKIM signing for the outbound relay — active only when all three are set.
    # Dormant belt-and-braces: production signatures normally come from the
    # smarthost (e.g. SES Easy-DKIM). An unusable key degrades to unsigned relay.
    dkim_domain: str | None = None
    dkim_selector: str | None = None
    dkim_key_path: Path | None = None
    # More signing keys, one per mail domain (`PYEXCHANGE_DKIM_KEYS`, comma-separated
    # `domain:selector:key-path`): the relay signs each message with the key of its RFC5322.From
    # domain, so DKIM aligns for every domain we hold a key for; mail from any other domain is
    # signed with the primary key above. `dkim_keys_invalid` names the entries that were not
    # usable (malformed, or a domain given twice) so startup can warn instead of crashing.
    dkim_keys: tuple[tuple[str, str, Path], ...] = ()
    dkim_keys_invalid: tuple[str, ...] = ()
    # Where the keys the admin pages make are kept (`PYEXCHANGE_DKIM_DIR`).
    dkim_dir: Path = Path("/etc/pyexchangeserver/dkim")
    # EHLO/HELO name for outbound SMTP (smarthost and direct-MX alike). This
    # box's socket.getfqdn() is mailhost-1, which is meaningless to a
    # receiving MTA — direct-MX delivery requires this be set to a real name
    # under the sending domain (e.g. mail.example.org). None keeps aiosmtplib's
    # own getfqdn() fallback (a startup WARNING fires on the direct-MX path
    # when unset, since that's the path with no smarthost to hide behind).
    # It is also the name our own SMTP listeners (25, 587, 465) give in the
    # greeting and the EHLO answer, so those do not show the machine's name
    # unset, aiosmtpd's own getfqdn() fallback applies there too.
    helo_name: str | None = None
    # Local source IP to bind for OUTBOUND direct-MX SMTP sockets (aiosmtplib
    # source_address). Binding the box's IPv4 forces IPv4 delivery and pins the
    # source IP for PTR/SPF alignment — needed when the box has a global IPv6
    # with no valid reverse-DNS (M365/Gmail defer such IPv6 senders with 450).
    # None (default) keeps the OS default (dual-stack, may prefer IPv6).
    outbound_source_ip: str | None = None

    # Authenticated submission (MSA, RFC 6409) — the port standard mail clients send
    # through. Two listeners bind only when a TLS cert is configured: STARTTLS on
    # ``msa_submission_port`` (the 587 role) and implicit TLS on ``msa_smtps_port``
    # (the 465 role). Both require SMTP AUTH against the shared credential store.
    # Non-privileged defaults for local dev; bind 587/465 in production.
    # Same multi-host tuple as `smtp_host` (see `_parse_hosts`) — a single
    # value binds exactly as before; a comma-separated list adds one socket
    # per additional host (real IPv4+IPv6).
    msa_host: tuple[str, ...] = ("127.0.0.1",)
    msa_submission_port: int = 1587
    msa_smtps_port: int = 1465

    # Inbound-auth: trace/Authentication-Results stamping + SPF/DKIM/DMARC
    # verification on MX-ingress delivery. ON for a deployed server: `from_env`
    # reads PYEXCHANGE_INBOUND_AUTH with a default of on, and `0` turns it off.
    # The field's own default stays off so a Config built in code (the tests, the
    # tools) does no DNS on the delivery path unless it asks to. `authserv_id` is the
    # RFC 8601 authserv-id in the stamped Authentication-Results header; None
    # defaults to `helo_name`, else `socket.getfqdn()`, at call time (not resolved
    # here, so the config object stays a cheap, side-effect-free snapshot).
    inbound_auth_enabled: bool = False
    authserv_id: str | None = None
    # ARC inbound-chain verification (RFC 8617): the sealer domains
    # (ARC-Seal `d=`) this deployment operator trusts enough to let a
    # validated (cv=pass) chain that itself observed a DMARC pass override a
    # DMARC-fail Junk disposition back to Inbox (see
    # `smtp.inbound._arc_override_disposition`). Empty (default) means the
    # override can structurally never fire — ARC verification still runs and
    # stamps `arc=` (when `inbound_auth_enabled`), but purely informationally.
    arc_trusted_sealers: frozenset[str] = frozenset()
    # Trusted forwarders (`smtp.forwarders`): the (envelope domain, authserv-id) pairs of
    # `PYEXCHANGE_FORWARDER_PROVIDERS`, added to the built-in Outlook.com and Gmail ones;
    # `forwarder_providers_ignored` names the entries that were not usable, so startup can warn.
    forwarder_providers: tuple[tuple[str, str], ...] = ()
    forwarder_providers_ignored: tuple[str, ...] = ()

    # SRS (Sender Rewriting Scheme): rewrites the envelope sender
    # on a redirect-rule forward so the forwarded copy's bounce path leads
    # back here, and decodes it again on the inbound reverse path. `None` ⇒
    # SRS off — the reverse hook is a byte-identical no-op on the delivery
    # path. `srs_domain` is the forwarding domain `srs_forward` mints SRS0
    # addresses under (consumed starting with the redirect-rule action).
    srs_secret: str | None = None
    srs_domain: str | None = None

    # rspamd content spam filtering (`pyexchangeserver.rspamd`). `rspamd_url`
    # is the rspamd normal worker's base URL (`PYEXCHANGE_RSPAMD_URL`, e.g. http://127.0.0.1:11333);
    # EMPTY (the default) = OFF -- internet mail is delivered exactly as before and no request is
    # ever made. `rspamd_timeout` bounds every request to rspamd, in seconds. `rspamd_password` is
    # the controller password used when teaching rspamd from the user's Junk moves; it is kept out
    # of the dataclass repr so it cannot leak through a logged Config. The controller is reached at
    # `rspamd_controller_url`, or -- unset -- at the same host as `rspamd_url` on port 11334.
    # `rspamd_invalid` names the env vars whose value was unusable (the feature falls back to the
    # default / off) so startup can warn instead of crashing.
    rspamd_url: str | None = None
    rspamd_timeout: float = 5.0
    rspamd_password: str | None = field(default=None, repr=False)
    rspamd_controller_url: str | None = None
    rspamd_invalid: tuple[str, ...] = ()

    # Mail front-door hardening. `greylist_enabled` (`PYEXCHANGE_GREYLIST`, default
    # ON; `0` = off) lets the MX answer `451 4.7.1` at the end of DATA when rspamd asks for a
    # deferral (see `pyexchangeserver.smtp.greylist`); it does nothing without `rspamd_url`.
    # `greylist_min_wait` (`PYEXCHANGE_GREYLIST_MIN_WAIT`, seconds, default 300 = rspamd's own
    # greylist timeout) is how long after the first deferral the SAME message is accepted whatever
    # rspamd still says -- the guard against a retry being deferred for ever.
    greylist_enabled: bool = True
    greylist_min_wait: float = 300.0
    # Connection / message rate limits on the MX port and the submission ports (see
    # `pyexchangeserver.smtp.limits`); `smtp_limits_enabled` is `PYEXCHANGE_SMTP_LIMITS` (default
    # ON). Per client address (IPv6 by /64): at most `smtp_max_connections` at once and
    # `smtp_connections_per_minute` new ones a minute (refused `421 4.7.0`); per session at most
    # `smtp_messages_per_connection` messages; per message at most `smtp_recipients_per_message`
    # recipients (`452 4.5.3`); per client address at most `smtp_messages_per_hour` messages an hour
    # (`451 4.7.1`). An AUTHENTICATED session is limited per account instead -- at most
    # `smtp_auth_messages_per_hour` an hour and `smtp_auth_recipients_per_message` recipients per
    # message. Loopback, the server's own addresses and `smtp_limit_exempt` (IPs / CIDRs,
    # `PYEXCHANGE_SMTP_LIMIT_EXEMPT`) are never limited. Env names: `PYEXCHANGE_SMTP_` +
    # `MAX_CONNECTIONS`, `CONNECTIONS_PER_MINUTE`, `MESSAGES_PER_CONNECTION`,
    # `RECIPIENTS_PER_MESSAGE`, `MESSAGES_PER_HOUR`, `AUTH_MESSAGES_PER_HOUR`,
    # `AUTH_RECIPIENTS_PER_MESSAGE`.
    smtp_limits_enabled: bool = True
    smtp_max_connections: int = 10
    smtp_connections_per_minute: int = 30
    smtp_messages_per_connection: int = 100
    smtp_recipients_per_message: int = 100
    smtp_messages_per_hour: int = 200
    smtp_auth_messages_per_hour: int = 500
    smtp_auth_recipients_per_message: int = 500
    smtp_limit_exempt: tuple[str, ...] = ()
    # Ceilings for the whole process whatever the client addresses (`smtp_max_total_connections`,
    # `smtp_data_memory_mib`, `smtp_data_timeout` seconds; `PYEXCHANGE_SMTP_MAX_TOTAL_CONNECTIONS`,
    # `PYEXCHANGE_SMTP_DATA_MEMORY_MIB`, `PYEXCHANGE_SMTP_DATA_TIMEOUT`): see the module docstring
    # of `pyexchangeserver.smtp.limits`.
    smtp_max_total_connections: int = 200
    smtp_data_memory_mib: int = 128
    smtp_data_timeout: float = 900.0
    # How many inbound messages at once may be in their SPF / DKIM / DMARC checks, whose DNS lookups
    # hold a worker of the shared executor for seconds (`PYEXCHANGE_SMTP_INBOUND_AUTH_CONCURRENCY`).
    smtp_inbound_auth_concurrency: int = 3
    # Free MiB the volume of the database must keep for mail to be accepted (`452 4.3.1` below it;
    # `PYEXCHANGE_SMTP_MIN_FREE_MIB`, see `pyexchangeserver.smtp.diskguard`).
    smtp_min_free_mib: int = 512
    smtp_limit_exempt_ignored: tuple[str, ...] = ()
    # A HELO / EHLO that claims to be THIS server (its host name, a mail domain it serves, an
    # address it listens on) from a client that is not (`PYEXCHANGE_HELO_FORGERY_REJECT`, default
    # ON) is refused `550 5.7.1` at MAIL FROM, unauthenticated sessions only. `helo_own_names`
    # (`PYEXCHANGE_HELO_OWN_NAMES`, comma-separated host names / domains / IP addresses) adds
    # identities to the ones derived from `helo_name`, `authserv_id`, `srs_domain`, `dkim_domain`
    # and the domains of the local users' addresses.
    helo_forgery_reject: bool = True
    helo_own_names: frozenset[str] = frozenset()
    # The system mailbox that receives the DMARC aggregate reports (the `rua=` address of the
    # domain's `_dmarc` record), read by `pyexchange-admin dmarc-report`
    # (`PYEXCHANGE_DMARC_REPORT_ADDRESS`). Unset: the one local user named `dmarc-reports@...`.
    dmarc_report_address: str | None = None
    # Env names of the settings above whose value was unusable (the default is used), so
    # startup can warn instead of crashing.
    hardening_invalid: tuple[str, ...] = ()

    # The web UI (`pyexchangeserver.web`): a second aiohttp listener in this
    # process. `web_port` None (PYEXCHANGE_WEB_PORT empty, the default) = OFF and the web package
    # is not even imported. `web_host` defaults to `http_host`. `web_origin` is the public origin
    # the browser sees (Origin checks, cookie rules), never derived from the Host header.
    # `web_require_totp` is used by two-step sign-in and `web_max_streams` by live
    # updates. `web_warm_interval` is the seconds between the keep-warm reads of the Inbox
    # page for users with a live web session (0 = off; a Config built in code has it off, the
    # environment's default is DEFAULT_WEB_WARM_INTERVAL).
    # `web_dev` is for the throwaway local instance only: http on loopback.
    # Invalid values fall back and are named in `web_invalid`; an invalid REQUIRE_TOTP falls back
    # to REQUIRED (the safe side), an invalid DEV to off. `web_startup_errors` lists the
    # combinations the server refuses to start with.
    web_port: int | None = None
    web_host: tuple[str, ...] = ("127.0.0.1",)
    web_origin: str | None = None
    web_origin_invalid: bool = False
    web_max_body_bytes: int = DEFAULT_HTTP_MAX_BODY_BYTES
    web_require_totp: bool = False
    web_max_streams: int = 200
    web_warm_interval: int = 0
    web_dev: bool = False
    web_invalid: tuple[str, ...] = ()
    # The admin overlay this config was built with (name without the prefix, value), sorted: what
    # the running process was started with, so the settings panel can tell a stored value that is
    # not in force yet ("pending") from one that is. Holds secrets: never in a repr.
    overlay_in_force: tuple[tuple[str, str], ...] = field(default=(), repr=False)

    # Direct mode (`PYEXCHANGE_DIRECT_TLS`, set by the setup wizard): no proxy in
    # front. One TLS listener (`direct_https_port`, on `http_host`) serves the protocol app and,
    # for the Host `direct_web_host`, the web app; a plain listener (`direct_http_port`) answers
    # ACME HTTP-01 and redirects the rest to https. The client address is the socket's.
    direct_tls: bool = False
    direct_web_host: str | None = None
    direct_https_port: int = 443
    direct_http_port: int = 80

    # First run: `PYEXCHANGE_SETUP_PORT` set (and no user yet, and `setup_complete`
    # unset) makes `__main__` run only the setup wizard on that port. `state_dir`
    # (`PYEXCHANGE_STATE_DIR`) holds what the server makes for itself: the setup certificate, the
    # ACME account and the certificates.
    setup_port: int | None = None
    setup_host: tuple[str, ...] = ("0.0.0.0",)
    state_dir: Path | None = None

    # How the process is run: `PYEXCHANGE_DEPLOYMENT=docker` is set by the image. It
    # makes the admin panels name docker / compose commands instead of systemctl ones, and the safe
    # apply of settings restart the server itself (`selfrestart.py`: no helper, the supervisor's
    # restart policy brings it back). `PYEXCHANGE_SELF_RESTART=1` turns that same self-restart on
    # under systemd's Restart=always when no helper is installed. Any other deployment value is
    # ignored.
    deployment: str = ""
    self_restart_flag: bool = False

    # Where a container sends its alerts for the administrator's phone (`PYX_NTFY_URL`: the address
    # of an ntfy topic). The name, and the file it comes from (secrets/monitor.env), are the
    # monitor's, so that it is entered once. Outside a container the root helper has it
    # (`adminops.pushhook`). Whoever knows it can read the alerts: it is kept out of the repr.
    ntfy_url: str | None = field(default=None, repr=False)

    # Level for the project's own `pyexchangeserver` logger namespace (the root
    # logger and third-party libraries stay at WARNING — see __main__). Standard
    # level names, case-insensitive; an invalid value falls back to INFO and
    # `log_level_invalid` records it so startup can warn instead of crashing.
    log_level: str = "INFO"
    log_level_invalid: str | None = None

    # Per-source-IP auth failure limiter for SMTP AUTH (and EAS/EWS/
    # Autodiscover behind `trusted_proxies`; see `pyexchangeserver.authlimit`):
    # `threshold` DISTINCT failed credentials within `window`
    # seconds block the IP for the first rung of `blocks` (seconds), each
    # further offence climbs one rung, the last rung is the cap. Invalid env
    # values fall back to these defaults; `auth_limit_invalid` names them so
    # startup can warn instead of crashing.
    auth_limit_enabled: bool = True
    auth_limit_threshold: int = 5
    auth_limit_window: int = 900
    auth_limit_blocks: tuple[int, ...] = (900, 3600, 21600, 86400)
    auth_limit_invalid: tuple[str, ...] = ()

    # The admin panel's IP allow-list (`PYEXCHANGE_ADMIN_ALLOW_IPS`, comma-separated IPs / CIDRs,
    # as `trusted_proxies`): empty (the default) = every address may reach /admin. Entries that
    # are neither an address nor a network are dropped and named in `admin_allow_ips_ignored`.
    admin_allow_ips: tuple[str, ...] = ()
    admin_allow_ips_ignored: tuple[str, ...] = ()

    # Reverse proxies whose X-Real-IP / X-Forwarded-For headers are believed
    # (`PYEXCHANGE_TRUSTED_PROXIES`, comma-separated IPs/CIDRs, stored as canonical
    # network strings). Without a proxy, non-loopback listeners use the socket peer.
    # `trusted_proxies_ignored` names unparseable entries for the startup warning.
    trusted_proxies: tuple[str, ...] = ()
    trusted_proxies_ignored: tuple[str, ...] = ()

    # Capture mode for designated TEST mailboxes (see `pyexchangeserver.trafficcapture`):
    # every EAS/EWS/Autodiscover request authenticated as one of `capture_mailboxes`
    # (primary addresses, lower-cased) is recorded -- request and response, redacted --
    # to `capture_dir`. Empty (the default) = capture is OFF and costs one dict lookup
    # per request. `capture_mailboxes_ignored` names list entries without an `@`, so
    # startup can warn about them.
    capture_mailboxes: frozenset[str] = frozenset()
    capture_mailboxes_ignored: tuple[str, ...] = ()
    capture_dir: Path = Path("captures")

    @property
    def header_limits(self) -> HeaderLimits:
        """The message header limits every ingress point enforces (see ``max_header_bytes``)."""
        return HeaderLimits(
            max_bytes=self.max_header_bytes,
            max_field_bytes=self.max_header_field_bytes,
            max_fields=self.max_header_fields,
            max_parts=self.max_mime_parts,
        )

    @property
    def in_docker(self) -> bool:
        return self.deployment == "docker"

    @property
    def self_restart(self) -> bool:
        """The server restarts itself for a safe apply (a container, or ``SELF_RESTART=1``)."""
        return self.in_docker or self.self_restart_flag

    @property
    def direct_client_ip(self) -> bool:
        """Use the socket peer on direct HTTPS and on a standalone network listener."""
        return self.direct_tls or (
            not self.trusted_proxies and any(not is_loopback_host(h) for h in self.http_host)
        )

    def listener_startup_errors(self) -> tuple[str, ...]:
        """Check the actual bind addresses, including explicit environment overrides."""
        listeners = {"HTTP_HOST": self.http_host}
        if self.web_port is not None and not self.direct_tls:
            listeners["WEB_HOST"] = self.web_host
        errors: list[str] = []
        for setting, hosts in listeners.items():
            remote = [h for h in hosts if not is_loopback_host(h)]
            if not remote:
                continue
            if not self.auth_limit_enabled:
                errors.append(
                    f"PYEXCHANGE_AUTH_LIMIT must be on for non-loopback PYEXCHANGE_{setting}"
                )
            if self.tls_cert and self.tls_key:
                continue
            if not self.trusted_proxies or any(parse_bind_address(h) is None for h in remote):
                errors.append(
                    f"PYEXCHANGE_{setting} requires PYEXCHANGE_TLS_CERT and PYEXCHANGE_TLS_KEY "
                    "outside loopback unless using a private bind with PYEXCHANGE_TRUSTED_PROXIES"
                )
        return tuple(errors)

    def web_startup_errors(self) -> tuple[str, ...]:
        """Why the web UI must not start with this configuration (empty when it may).

        Only meaningful with ``web_port`` set; each message names the setting to fix. Checked by
        ``__main__`` before anything is opened: the server refuses to start rather than run the
        web UI with its safeguards off.
        """
        if self.web_port is None and not self.direct_tls:
            return ()
        errors: list[str] = []
        if self.direct_tls and not self.direct_web_host:
            errors.append(
                "PYEXCHANGE_DIRECT_WEB_HOST is required when PYEXCHANGE_DIRECT_TLS is set "
                "(the Host name of the web UI, e.g. webmail.example)"
            )
        if self.direct_tls and not (self.tls_cert and self.tls_key):
            errors.append(
                "PYEXCHANGE_TLS_CERT and PYEXCHANGE_TLS_KEY are required when "
                "PYEXCHANGE_DIRECT_TLS is set"
            )
        if self.web_origin_invalid:
            errors.append(
                "PYEXCHANGE_WEB_ORIGIN is not an origin (expected scheme://host[:port], "
                "e.g. https://webmail.example)"
            )
        elif self.web_origin is None:
            errors.append(
                "PYEXCHANGE_WEB_ORIGIN is required when PYEXCHANGE_WEB_PORT is set "
                "(the public origin, e.g. https://webmail.example)"
            )
        elif not self.web_origin.startswith("https://") and not self.web_dev:
            errors.append(
                "PYEXCHANGE_WEB_ORIGIN must be https:// (http:// is allowed only with "
                "PYEXCHANGE_WEB_DEV on a loopback host)"
            )
        if not self.trusted_proxies and not self.web_dev and not self.direct_tls:
            errors.append(
                "PYEXCHANGE_TRUSTED_PROXIES must be set when PYEXCHANGE_WEB_PORT is set: "
                "without it the sign-in failure limiter is silently off"
            )
        web_binds = self.http_host if self.direct_tls else self.web_host
        if self.web_dev and not all(is_loopback_host(h) for h in web_binds):
            errors.append(
                "PYEXCHANGE_WEB_DEV is refused unless PYEXCHANGE_WEB_HOST is a loopback address"
            )
        return tuple(errors)

    @classmethod
    def from_env(cls, overlay: Mapping[str, str] | None = None) -> Config:
        """The configuration from the environment.

        ``overlay`` (setting name without ``PYEXCHANGE_`` -> text) is what the admin panel stored
        in the database: it is looked at only for a setting the environment does not set, so the
        env file wins. ``None`` or an empty overlay changes nothing.
        """
        token = _OVERLAY.set(overlay or None)
        try:
            built = cls._from_env()
        finally:
            _OVERLAY.reset(token)
        if overlay:
            built = replace(built, overlay_in_force=tuple(sorted(overlay.items())))
        return built

    @classmethod
    def _from_env(cls) -> Config:
        # A defaults instance: with slots=True, ``cls.field`` yields the slot
        # descriptor rather than the default value, so read defaults from here.
        d = cls()
        cert = _env("TLS_CERT", "")
        key = _env("TLS_KEY", "")
        raw_reload = _env("TLS_RELOAD_INTERVAL", "").strip()
        tls_reload_invalid = False
        tls_reload_interval = d.tls_reload_interval
        if raw_reload:
            try:
                tls_reload_interval = float(raw_reload)
                if not (tls_reload_interval >= 0) or tls_reload_interval == float("inf"):
                    raise ValueError(raw_reload)
            except ValueError:
                tls_reload_interval = d.tls_reload_interval
                tls_reload_invalid = True
        dkim_key = _env("DKIM_KEY_PATH", "")
        dkim_keys, dkim_keys_invalid = parse_dkim_keys(
            _env("DKIM_KEYS", ""), _env("DKIM_DOMAIN", "") or None
        )
        raw_level = _env("LOG_LEVEL", d.log_level)
        log_level, level_ok = _parse_log_level(raw_level)
        forwarder_providers, forwarder_providers_ignored = _parse_forwarder_providers(
            _env("FORWARDER_PROVIDERS", "")
        )
        bad: list[str] = []
        lim_on, ok = _parse_bool(_env("AUTH_LIMIT", ""), d.auth_limit_enabled)
        if not ok and _env("AUTH_LIMIT", ""):
            bad.append("AUTH_LIMIT")
        lim_threshold, ok = _parse_pos_int(
            _env("AUTH_LIMIT_THRESHOLD", str(d.auth_limit_threshold)), d.auth_limit_threshold
        )
        if not ok:
            bad.append("AUTH_LIMIT_THRESHOLD")
        lim_window, ok = _parse_pos_int(
            _env("AUTH_LIMIT_WINDOW", str(d.auth_limit_window)), d.auth_limit_window
        )
        if not ok:
            bad.append("AUTH_LIMIT_WINDOW")
        lim_blocks, ok = _parse_ladder(
            _env("AUTH_LIMIT_BLOCKS", ",".join(map(str, d.auth_limit_blocks))),
            d.auth_limit_blocks,
        )
        if not ok:
            bad.append("AUTH_LIMIT_BLOCKS")
        max_body, max_body_ok = _parse_pos_int(
            _env("HTTP_MAX_BODY_BYTES", str(d.http_max_body_bytes)), d.http_max_body_bytes
        )
        header_bad: list[str] = []
        max_header, ok = _parse_pos_int(
            _env("MAX_HEADER_BYTES", str(d.max_header_bytes)), d.max_header_bytes
        )
        if not ok:
            header_bad.append("MAX_HEADER_BYTES")
        max_header_field, ok = _parse_pos_int(
            _env("MAX_HEADER_FIELD_BYTES", str(d.max_header_field_bytes)), d.max_header_field_bytes
        )
        if not ok:
            header_bad.append("MAX_HEADER_FIELD_BYTES")
        max_header_fields, ok = _parse_pos_int(
            _env("MAX_HEADER_FIELDS", str(d.max_header_fields)), d.max_header_fields
        )
        if not ok:
            header_bad.append("MAX_HEADER_FIELDS")
        max_parts, ok = _parse_pos_int(
            _env("MAX_MIME_PARTS", str(d.max_mime_parts)), d.max_mime_parts
        )
        if not ok:
            header_bad.append("MAX_MIME_PARTS")
        trusted_proxies, trusted_ignored = _parse_networks(_env("TRUSTED_PROXIES", ""))
        admin_allow, admin_allow_ignored = _parse_networks(_env("ADMIN_ALLOW_IPS", ""))
        rspamd_bad: list[str] = []
        rspamd_url, ok = _parse_http_url(_env("RSPAMD_URL", ""))
        if not ok:
            rspamd_bad.append("RSPAMD_URL")
        rspamd_controller_url, ok = _parse_http_url(_env("RSPAMD_CONTROLLER_URL", ""))
        if not ok:
            rspamd_bad.append("RSPAMD_CONTROLLER_URL")
        rspamd_timeout, ok = _parse_pos_seconds(
            _env("RSPAMD_TIMEOUT", str(d.rspamd_timeout)), d.rspamd_timeout
        )
        if not ok:
            rspamd_bad.append("RSPAMD_TIMEOUT")
        capture_mailboxes, capture_ignored = _parse_mailboxes(_env("CAPTURE_MAILBOXES", ""))
        capture_dir = _env("CAPTURE_DIR", "").strip()
        hard_bad: list[str] = []

        def flag(name: str, default: bool) -> bool:
            value, valid = _parse_bool(_env(name, ""), default)
            if not valid and _env(name, "").strip():
                hard_bad.append(name)
            return value

        def count(name: str, default: int) -> int:
            value, valid = _parse_pos_int(_env(name, str(default)), default)
            if not valid:
                hard_bad.append(name)
            return value

        greylist_min_wait, ok = _parse_pos_seconds(
            _env("GREYLIST_MIN_WAIT", str(d.greylist_min_wait)), d.greylist_min_wait
        )
        if not ok:
            hard_bad.append("GREYLIST_MIN_WAIT")
        data_timeout, ok = _parse_pos_seconds(
            _env("SMTP_DATA_TIMEOUT", str(d.smtp_data_timeout)), d.smtp_data_timeout
        )
        if not ok:
            hard_bad.append("SMTP_DATA_TIMEOUT")
        limit_exempt, limit_exempt_ignored = _parse_networks(_env("SMTP_LIMIT_EXEMPT", ""))
        helo_own_names = frozenset(
            n.strip().lower().rstrip(".")
            for n in _env("HELO_OWN_NAMES", "").split(",")
            if n.strip()
        )
        web_bad: list[str] = []
        web_port, ok = _parse_port(_env("WEB_PORT", ""))
        if not ok:
            web_bad.append("WEB_PORT")
        web_origin, web_origin_ok = _parse_origin(_env("WEB_ORIGIN", ""))
        web_max_body, ok = _parse_pos_int(_env("WEB_MAX_BODY", str(max_body)), max_body)
        if not ok:
            web_bad.append("WEB_MAX_BODY")
        web_streams, ok = _parse_pos_int(
            _env("WEB_MAX_STREAMS", str(d.web_max_streams)), d.web_max_streams
        )
        if not ok:
            web_bad.append("WEB_MAX_STREAMS")
        web_warm, ok = _parse_nonneg_int(
            _env("WEB_WARM_INTERVAL", str(DEFAULT_WEB_WARM_INTERVAL)), DEFAULT_WEB_WARM_INTERVAL
        )
        if not ok:
            web_bad.append("WEB_WARM_INTERVAL")
        raw_totp = _env("WEB_REQUIRE_TOTP", "").strip()
        web_totp, ok = _parse_bool(raw_totp, True)  # unparseable -> required: the safe side
        if not raw_totp:
            web_totp = d.web_require_totp
        elif not ok:
            web_bad.append("WEB_REQUIRE_TOTP")
        direct_tls, ok = _parse_bool(_env("DIRECT_TLS", ""), False)
        if not ok and _env("DIRECT_TLS", "").strip():
            web_bad.append("DIRECT_TLS")
        direct_web_host = _env("DIRECT_WEB_HOST", "").strip().rstrip(".").lower() or None
        direct_https_port, ok = _parse_pos_int(_env("DIRECT_HTTPS_PORT", ""), d.direct_https_port)
        if not ok and _env("DIRECT_HTTPS_PORT", "").strip():
            web_bad.append("DIRECT_HTTPS_PORT")
        direct_http_port, ok = _parse_pos_int(_env("DIRECT_HTTP_PORT", ""), d.direct_http_port)
        if not ok and _env("DIRECT_HTTP_PORT", "").strip():
            web_bad.append("DIRECT_HTTP_PORT")
        web_dev, ok = _parse_bool(_env("WEB_DEV", ""), False)
        if not ok and _env("WEB_DEV", "").strip():
            web_bad.append("WEB_DEV")
        setup_port, ok = _parse_port(_env("SETUP_PORT", ""))
        if not ok:
            web_bad.append("SETUP_PORT")
        state_dir = _env("STATE_DIR", "").strip()
        migrations_dir = _env("MIGRATIONS_DIR", "").strip()
        deployment = _env("DEPLOYMENT", "").strip().lower()
        self_restart_flag, _ok = _parse_bool(_env("SELF_RESTART", ""), False)
        # The installer keeps SETUP_PORT even after setup. Only the wizard itself needs its
        # wildcard bind. A reverse proxy supplies the private HTTP bind, never the SMTP binds.
        explicit_http = _parse_hosts(_env("HTTP_HOST", ""))
        http_host = explicit_http or (("0.0.0.0",) if direct_tls else d.http_host)
        mail_defaults = ("0.0.0.0",) if direct_tls or trusted_proxies else d.smtp_host
        return cls(
            deployment=deployment if deployment == "docker" else "",
            self_restart_flag=self_restart_flag,
            ntfy_url=os.environ.get("PYX_NTFY_URL", "").strip() or None,
            database_url=_env("DATABASE_URL", d.database_url),
            migrations_dir=Path(migrations_dir) if migrations_dir else None,
            http_host=http_host,
            http_port=int(_env("HTTP_PORT", str(d.http_port))),
            tls_cert=Path(cert) if cert else None,
            tls_key=Path(key) if key else None,
            tls_reload_interval=tls_reload_interval,
            tls_reload_invalid=tls_reload_invalid,
            http_max_body_bytes=max_body,
            http_max_body_invalid=not max_body_ok,
            http_max_connections=count("HTTP_MAX_CONNECTIONS", d.http_max_connections),
            http_max_connections_per_address=count(
                "HTTP_MAX_CONNECTIONS_PER_ADDRESS", d.http_max_connections_per_address
            ),
            max_header_bytes=max_header,
            max_header_field_bytes=max_header_field,
            max_header_fields=max_header_fields,
            max_mime_parts=max_parts,
            header_limits_invalid=tuple(header_bad),
            smtp_host=_parse_hosts(_env("SMTP_HOST", "")) or mail_defaults,
            smtp_port=int(_env("SMTP_PORT", str(d.smtp_port))),
            smtp_mx_auth=flag("SMTP_MX_AUTH", d.smtp_mx_auth),
            smarthost=_env("SMARTHOST", "") or None,
            smarthost_user=_env("SMARTHOST_USER", "") or None,
            smarthost_password=_env("SMARTHOST_PASSWORD", "") or None,
            dkim_domain=_env("DKIM_DOMAIN", "") or None,
            dkim_selector=_env("DKIM_SELECTOR", "") or None,
            dkim_key_path=Path(dkim_key) if dkim_key else None,
            dkim_keys=dkim_keys,
            dkim_keys_invalid=dkim_keys_invalid,
            dkim_dir=Path(_env("DKIM_DIR", "")) if _env("DKIM_DIR", "") else d.dkim_dir,
            helo_name=_env("HELO_NAME", "") or None,
            outbound_source_ip=_env("OUTBOUND_SOURCE_IP", "") or None,
            msa_host=_parse_hosts(_env("MSA_HOST", "")) or mail_defaults,
            msa_submission_port=int(_env("MSA_SUBMISSION_PORT", str(d.msa_submission_port))),
            msa_smtps_port=int(_env("MSA_SMTPS_PORT", str(d.msa_smtps_port))),
            inbound_auth_enabled=flag("INBOUND_AUTH", True),
            authserv_id=_env("INBOUND_AUTHSERV_ID", "") or None,
            arc_trusted_sealers=frozenset(
                d.strip().lower() for d in _env("ARC_TRUSTED_SEALERS", "").split(",") if d.strip()
            ),
            forwarder_providers=forwarder_providers,
            forwarder_providers_ignored=forwarder_providers_ignored,
            srs_secret=_env("SRS_SECRET", "") or None,
            srs_domain=_env("SRS_DOMAIN", "") or None,
            rspamd_url=rspamd_url,
            rspamd_timeout=rspamd_timeout,
            rspamd_password=_env("RSPAMD_PASSWORD", "") or None,
            rspamd_controller_url=rspamd_controller_url,
            rspamd_invalid=tuple(rspamd_bad),
            greylist_enabled=flag("GREYLIST", d.greylist_enabled),
            greylist_min_wait=greylist_min_wait,
            smtp_limits_enabled=flag("SMTP_LIMITS", d.smtp_limits_enabled),
            smtp_max_connections=count("SMTP_MAX_CONNECTIONS", d.smtp_max_connections),
            smtp_connections_per_minute=count(
                "SMTP_CONNECTIONS_PER_MINUTE", d.smtp_connections_per_minute
            ),
            smtp_messages_per_connection=count(
                "SMTP_MESSAGES_PER_CONNECTION", d.smtp_messages_per_connection
            ),
            smtp_recipients_per_message=count(
                "SMTP_RECIPIENTS_PER_MESSAGE", d.smtp_recipients_per_message
            ),
            smtp_messages_per_hour=count("SMTP_MESSAGES_PER_HOUR", d.smtp_messages_per_hour),
            smtp_auth_messages_per_hour=count(
                "SMTP_AUTH_MESSAGES_PER_HOUR", d.smtp_auth_messages_per_hour
            ),
            smtp_auth_recipients_per_message=count(
                "SMTP_AUTH_RECIPIENTS_PER_MESSAGE", d.smtp_auth_recipients_per_message
            ),
            smtp_limit_exempt=limit_exempt,
            smtp_max_total_connections=count(
                "SMTP_MAX_TOTAL_CONNECTIONS", d.smtp_max_total_connections
            ),
            smtp_data_memory_mib=count("SMTP_DATA_MEMORY_MIB", d.smtp_data_memory_mib),
            smtp_data_timeout=data_timeout,
            smtp_inbound_auth_concurrency=count(
                "SMTP_INBOUND_AUTH_CONCURRENCY", d.smtp_inbound_auth_concurrency
            ),
            smtp_min_free_mib=count("SMTP_MIN_FREE_MIB", d.smtp_min_free_mib),
            smtp_limit_exempt_ignored=limit_exempt_ignored,
            helo_forgery_reject=flag("HELO_FORGERY_REJECT", d.helo_forgery_reject),
            helo_own_names=helo_own_names,
            dmarc_report_address=_env("DMARC_REPORT_ADDRESS", "").strip().lower() or None,
            hardening_invalid=tuple(hard_bad),
            log_level=log_level,
            log_level_invalid=None if level_ok else raw_level,
            auth_limit_enabled=lim_on,
            auth_limit_threshold=lim_threshold,
            auth_limit_window=lim_window,
            auth_limit_blocks=lim_blocks,
            auth_limit_invalid=tuple(bad),
            admin_allow_ips=admin_allow,
            admin_allow_ips_ignored=admin_allow_ignored,
            trusted_proxies=trusted_proxies,
            trusted_proxies_ignored=trusted_ignored,
            capture_mailboxes=capture_mailboxes,
            capture_mailboxes_ignored=capture_ignored,
            capture_dir=Path(capture_dir) if capture_dir else d.capture_dir,
            web_port=web_port,
            web_host=_parse_hosts(_env("WEB_HOST", "")) or http_host,
            web_origin=web_origin,
            web_origin_invalid=not web_origin_ok,
            web_max_body_bytes=web_max_body,
            web_require_totp=web_totp,
            web_max_streams=web_streams,
            web_warm_interval=web_warm,
            web_dev=web_dev,
            direct_tls=direct_tls,
            direct_web_host=direct_web_host,
            direct_https_port=direct_https_port,
            direct_http_port=direct_http_port,
            setup_port=setup_port,
            setup_host=explicit_http or d.setup_host,
            state_dir=Path(state_dir) if state_dir else None,
            web_invalid=tuple(web_bad),
        )
