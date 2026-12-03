"""Connection and message rate limits for the SMTP listeners.

Port 25 faces the internet and the submission ports (587 / 465) share the process with everything
else, so a client that opens thousands of connections, or pours thousands of messages through one,
costs the whole server (file descriptors, the single SQLite writer, rspamd) before any filter looks
at it. This is the in-process equivalent of Postfix's ``anvil`` + ``smtpd_client_*_limit`` and of
Exim's ``smtp_accept_max_per_host`` / ``smtp_accept_max_per_connection``. The server is one
process, so the state is a plain in-memory table; a restart forgets it, which only ever errs towards
letting a client in.

Policy (defaults; every number is tunable, see ``Config.smtp_*``)
------------------------------------------------------------------
Per client address (IPv4 exact, IPv6 by /64 -- a routed /64 is the end-site allocation, so per
address keying would be bypassed for free; IPv4-mapped IPv6 as the IPv4 address):

* at most **10 concurrent connections** and **30 new connections a minute**: the 11th / 31st gets
  ``421 4.7.0`` *instead of the greeting* and the connection is closed (RFC 5321 section 3.8 lets a
  server answer 421 when it must refuse service; a refused connection attempt counts towards the
  minute, so a client that hammers stays out as long as it does);
* at most **100 messages per connection**: the next ``MAIL FROM`` gets ``451 4.7.1`` and the client
  reconnects (a sender that has this much for us opens another connection);
* at most **100 recipients per message** (RFC 5321 section 4.5.3.1.10 obliges a server to accept
  100): the 101st ``RCPT TO`` gets ``452 4.5.3 Too many recipients`` -- the status RFC 3463
  defines for exactly this, which a sending MTA understands as "send the rest in another
  transaction";
* at most **200 messages an hour**: ``MAIL FROM`` gets ``451 4.7.1`` (counted when the transaction
  starts, so a client that fails every RCPT is limited too -- a recipient-guessing run);
* at most **20 refused recipients per session** (an unknown mailbox, a wrong bounce-address
  check): the next ``RCPT TO`` gets ``421 4.7.0`` and the connection is closed, as Postfix does
  at its ``smtpd_hard_error_limit``. The recipient cap above counts only the recipients taken, so
  without this a client could ask about unlimited addresses (250 or 550) in one transaction, each
  a database lookup. Only an unauthenticated session is counted. Unlike the rest, this number is
  fixed (``MAX_REFUSED_RECIPIENTS``), not an environment setting.

An *authenticated* session is limited by **account** instead of address for the per-message and
hourly numbers (500 recipients, 500 messages an hour by default): a compromised mailbox spamming
out is the thing worth stopping there, and a household behind one NAT must not share one budget.
It is never refused a recipient for being unknown (it relays to any), so it never counts towards
the refused-recipient limit either. The connection-level limits apply before anyone has
authenticated and stay per address.

Never limited: loopback, a client that connects to this server's own address from that same address
(the box's own monitor reaches ``mail.<domain>`` that way), and the addresses / networks in
``PYEXCHANGE_SMTP_LIMIT_EXEMPT`` (e.g. a scan-to-email printer's fixed address). Nothing else is
exempt: the Canon printer of the field deployment connects once per scan, nowhere near a limit.

The implicit-TLS port (465) is limited the same way, but on the raw TCP connection, before the TLS
handshake and before any TLS state exists (``msa.ImplicitTLSListener``; a refused connection is
closed without a reply, since nothing can be said to it before TLS). Two more numbers bound the
handshake itself, fixed like ``MAX_REFUSED_RECIPIENTS`` rather than environment settings: at most
**100 connections in their handshake** at once whatever their addresses (``MAX_TLS_HANDSHAKES``; the
per-address limit is sidestepped by a routed IPv6 /48, which holds 65,536 networks of /64), counting
loopback and exempt addresses too, and **10 seconds** to finish it (``TLS_HANDSHAKE_TIMEOUT``).

Three more numbers bound the whole process whatever the addresses (a routed IPv6 /48 holds 65,536
networks of /64, and a few cloud hosts hold a few addresses, so the per-address numbers alone are
sidestepped): at most **200 open connections** in all (``421 4.3.2``), at most **128 MiB** of
message data held by DATA stages that have not finished reading (``451 4.3.2`` at the end of the
DATA of the message that went over; the sender retries), and at most **15 minutes** for one DATA
stage to arrive (the connection is dropped; the idle timer alone is re-armed by every byte, so a
client that trickles a byte every few minutes held its 32 MiB buffer for as long as it liked).
Loopback and exempt clients are outside all three.

Time is ``time.monotonic()`` (injectable ``clock``); memory is bounded (``max_tracked`` clients,
least recently seen idle ones evicted first); one INFO line per refusal kind per client per minute
(the rest are counted into the next line), metadata only.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import threading
import time
from collections import OrderedDict, deque
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from .. import clientaddr
from .datastage import REFUSE_DATA_MEMORY as REFUSE_DATA_MEMORY  # noqa: PLC0414
from .diagnostics import ClosedPeerMixin, ThreadedAuthSMTP

if TYPE_CHECKING:
    from ..config import Config

log = logging.getLogger(__name__)

#: IPv6 clients are keyed by this prefix length (see the module docstring).
IPV6_PREFIX = 64
DEFAULT_MAX_TRACKED = 10_000
CONNECTION_WINDOW = 60.0
MESSAGE_WINDOW = 3600.0
#: Refusal log lines per (client, kind) are at most this far apart.
LOG_INTERVAL = 60.0
#: Recipients an unauthenticated session may have refused before its next ``RCPT TO`` is answered
#: ``421`` and the connection closed. Postfix's ``smtpd_hard_error_limit`` default: a sender with a
#: few stale addresses stays far below it, and with the 200 messages an hour it bounds a client
#: address to about 4,000 refused recipients an hour.
MAX_REFUSED_RECIPIENTS = 20
#: Seconds a client gets to finish the TLS handshake on the implicit-TLS port (asyncio's default is
#: 60). A real client finishes in well under a second, so 10 leaves a slow mobile link room while
#: a peer that stalls or dribbles the handshake is let go six times sooner.
TLS_HANDSHAKE_TIMEOUT = 10.0
#: Connections to the implicit-TLS port that may be in their TLS handshake at once, whatever their
#: addresses. A real handshake lasts milliseconds, so 100 at once is far beyond real use, and a
#: full house costs only 100 descriptors and about 30 MiB (a TLS layer is about 300 KiB). With the
#: default of 10 connections per address, no single address can fill it.
MAX_TLS_HANDSHAKES = 100

REFUSE_BUSY = "421 4.3.2 Too many connections, try again later"
REFUSE_CONNECTIONS = "421 4.7.0 Too many connections from your address, try again later"
REFUSE_CONNECTION_RATE = "421 4.7.0 Too many connection attempts from your address, try again later"
REFUSE_SESSION_MESSAGES = "451 4.7.1 Too many messages in this session, reconnect to send more"
REFUSE_HOURLY = "451 4.7.1 Too many messages from your address, try again later"
REFUSE_HOURLY_ACCOUNT = "451 4.7.1 Too many messages from this account, try again later"
REFUSE_RECIPIENTS = "452 4.5.3 Too many recipients"
REFUSE_REFUSED_RECIPIENTS = "421 4.7.0 Too many refused recipients, closing the connection"


def _parse_ip(text: str | None) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    if not text:
        return None
    try:
        address = ipaddress.ip_address(text.split("%", 1)[0].strip())
    except ValueError:
        return None
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        return address.ipv4_mapped
    return address


@dataclass(frozen=True, slots=True)
class SmtpLimits:
    """The numbers (see the module docstring); ``enabled=False`` switches everything off."""

    enabled: bool = True
    max_connections: int = 10
    connections_per_minute: int = 30
    messages_per_connection: int = 100
    recipients_per_message: int = 100
    messages_per_hour: int = 200
    auth_messages_per_hour: int = 500
    auth_recipients_per_message: int = 500
    exempt: tuple[str, ...] = ()
    #: Open connections in all, whatever their addresses.
    max_total_connections: int = 200
    #: Bytes of message data DATA stages may hold at once, in all.
    data_memory: int = 128 * 1024 * 1024
    #: Seconds one DATA stage may take, from the 354 to the terminator.
    data_timeout: float = 900.0

    @classmethod
    def from_config(cls, config: Config) -> SmtpLimits:
        return cls(
            enabled=config.smtp_limits_enabled,
            max_connections=config.smtp_max_connections,
            connections_per_minute=config.smtp_connections_per_minute,
            messages_per_connection=config.smtp_messages_per_connection,
            recipients_per_message=config.smtp_recipients_per_message,
            messages_per_hour=config.smtp_messages_per_hour,
            auth_messages_per_hour=config.smtp_auth_messages_per_hour,
            auth_recipients_per_message=config.smtp_auth_recipients_per_message,
            exempt=config.smtp_limit_exempt,
            max_total_connections=config.smtp_max_total_connections,
            data_memory=config.smtp_data_memory_mib * 1024 * 1024,
            data_timeout=config.smtp_data_timeout,
        )


@dataclass(slots=True)
class _Client:
    open: int = 0
    attempts: deque[float] = field(default_factory=deque)
    last: float = 0.0


@dataclass(slots=True)
class Connection:
    """What the guard knows about one admitted connection (kept on the SMTP protocol object)."""

    key: str | None
    exempt: bool
    messages: int = 0
    released: bool = False
    #: Recipients refused so far in this session (see :meth:`SmtpGuard.recipient_refused`).
    refused: int = 0
    #: Set with the ``421`` that ends the session; :class:`GuardedSMTP` hangs up once it is written.
    hang_up: bool = False


class SmtpGuard:
    """The limiter shared by every SMTP listener of the process (see the module docstring)."""

    def __init__(
        self,
        limits: SmtpLimits | None = None,
        *,
        max_tracked: int = DEFAULT_MAX_TRACKED,
        ipv6_prefix: int = IPV6_PREFIX,
        exempt_loopback: bool = True,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """``exempt_loopback=False`` exists for the tests, whose clients are on loopback."""
        self.limits = limits or SmtpLimits()
        self._exempt_loopback = exempt_loopback
        self._max = max(1, max_tracked)
        self._v6_prefix = min(128, max(1, ipv6_prefix))
        self._clock = clock
        self._lock = threading.Lock()
        self._clients: OrderedDict[str, _Client] = OrderedDict()
        #: connections open now (not counting the exempt) and the DATA bytes reserved now
        self._total_open = 0
        self._data_held = 0
        #: hourly message start times per client address ("ip:<key>") or account ("acct:<addr>")
        self._hourly: OrderedDict[str, deque[float]] = OrderedDict()
        self._logged: OrderedDict[tuple[str, str], tuple[float, int]] = OrderedDict()
        self._exempt_nets = tuple(
            ipaddress.ip_network(entry, strict=False) for entry in self.limits.exempt
        )

    @classmethod
    def from_config(cls, config: Config) -> SmtpGuard | None:
        """The guard for ``config``, or ``None`` when the limits are switched off."""
        limits = SmtpLimits.from_config(config)
        return cls(limits) if limits.enabled else None

    # -- keys and exemptions --------------------------------------------------------------

    def key_for(self, ip: str | None) -> str | None:
        """The table key of a client address; ``None`` when there is no usable address."""
        address = _parse_ip(ip)
        if address is None:
            return None
        if isinstance(address, ipaddress.IPv6Address):
            return str(ipaddress.ip_network((address, self._v6_prefix), strict=False))
        return str(address)

    def is_exempt(self, ip: str | None, local_ip: str | None = None) -> bool:
        """Loopback, this server's own address talking to itself, or a configured exemption."""
        address = _parse_ip(ip)
        if address is None:
            return True  # no peer address (a unix socket, a test): nothing to key a limit on
        if address.is_loopback and self._exempt_loopback:
            return True
        local = _parse_ip(local_ip)
        if local is not None and local == address and not address.is_loopback:
            return True
        return any(address in net for net in self._exempt_nets if net.version == address.version)

    # -- connections ----------------------------------------------------------------------

    def admit(self, ip: str | None, local_ip: str | None = None) -> tuple[Connection, str | None]:
        """Register a new connection from ``ip``: ``(state, refusal)``.

        ``refusal`` is the ``421`` line to send instead of the greeting (the connection is then
        not counted as open and ``state`` needs no :meth:`release`); ``None`` admits it."""
        key = self.key_for(ip)
        if key is None or self.is_exempt(ip, local_ip):
            return Connection(key=None, exempt=True), None
        now = self._clock()
        limits = self.limits
        refusal: str | None = None
        with self._lock:
            client = self._client(key, now)
            while client.attempts and now - client.attempts[0] > CONNECTION_WINDOW:
                client.attempts.popleft()
            recent = len(client.attempts)
            client.attempts.append(now)
            # Only "is it at the limit" matters, so the newest limit+1 attempts are enough: a client
            # hammering a thousand times a second must not grow this without bound.
            while len(client.attempts) > limits.connections_per_minute + 1:
                client.attempts.popleft()
            if client.open >= limits.max_connections:
                refusal = REFUSE_CONNECTIONS
            elif recent >= limits.connections_per_minute:
                refusal = REFUSE_CONNECTION_RATE
            elif self._total_open >= limits.max_total_connections:
                refusal = REFUSE_BUSY
            else:
                client.open += 1
                self._total_open += 1
        if refusal is not None:
            self._note(key, "connections", now)
            return Connection(key=key, exempt=False, released=True), refusal
        return Connection(key=key, exempt=False), None

    def release(self, connection: Connection) -> None:
        """The connection ended (idempotent)."""
        if connection.exempt or connection.released or connection.key is None:
            return
        connection.released = True
        with self._lock:
            client = self._clients.get(connection.key)
            if client is not None and client.open > 0:
                client.open -= 1
                self._total_open = max(0, self._total_open - 1)

    # -- message data in memory -----------------------------------------------------------

    def reserve_data(self, connection: Connection | None, size: int) -> bool:
        """Take ``size`` bytes of the process-wide data budget for a DATA stage: whether there was
        room. An exempt or unguarded connection takes nothing and is always given room."""
        if connection is None or connection.exempt:
            return True
        with self._lock:
            if self._data_held + size > self.limits.data_memory:
                full = True
            else:
                self._data_held += size
                full = False
        if full:
            self._note(connection.key, "data-memory", self._clock())
        return not full

    def release_data(self, connection: Connection | None, size: int) -> None:
        """Give back what :meth:`reserve_data` took (``size`` the sum of what it granted)."""
        if connection is None or connection.exempt or size <= 0:
            return
        with self._lock:
            self._data_held = max(0, self._data_held - size)

    # -- messages -------------------------------------------------------------------------

    def start_message(self, connection: Connection | None, identity: str | None) -> str | None:
        """A ``MAIL FROM`` was accepted for parsing: the refusal reply, or ``None`` (and the
        transaction is counted)."""
        if connection is None or connection.exempt:
            return None
        limits = self.limits
        now = self._clock()
        if connection.messages >= limits.messages_per_connection:
            self._note(connection.key, "session-messages", now)
            return REFUSE_SESSION_MESSAGES
        if identity is not None:
            bucket, cap = f"acct:{identity.lower()}", limits.auth_messages_per_hour
            reply = REFUSE_HOURLY_ACCOUNT
        else:
            bucket, cap = f"ip:{connection.key}", limits.messages_per_hour
            reply = REFUSE_HOURLY
        with self._lock:
            window = self._hourly.get(bucket)
            if window is None:
                window = self._hourly[bucket] = deque()
                while len(self._hourly) > self._max:
                    self._hourly.popitem(last=False)
            else:
                self._hourly.move_to_end(bucket)
            while window and now - window[0] > MESSAGE_WINDOW:
                window.popleft()
            full = len(window) >= cap
            if not full:
                window.append(now)
        if full:
            self._note(bucket if identity is not None else connection.key, "hourly", now)
            return reply
        connection.messages += 1
        return None

    def check_recipient(
        self, connection: Connection | None, identity: str | None, accepted: int
    ) -> str | None:
        """A ``RCPT TO`` arrives with ``accepted`` recipients already taken: the refusal, or
        ``None``.

        An unauthenticated session that has had :data:`MAX_REFUSED_RECIPIENTS` recipients refused
        (:meth:`recipient_refused`) gets the ``421`` that ends it, before the address is looked at.
        The connection is flagged for :class:`GuardedSMTP` to hang up once that reply is written.
        """
        if connection is None or connection.exempt:
            return None
        if identity is None and connection.refused >= MAX_REFUSED_RECIPIENTS:
            connection.hang_up = True
            self._note(connection.key, "recipient-probing", self._clock())
            return REFUSE_REFUSED_RECIPIENTS
        cap = (
            self.limits.auth_recipients_per_message
            if identity is not None
            else self.limits.recipients_per_message
        )
        if accepted >= cap:
            self._note(connection.key, "recipients", self._clock())
            return REFUSE_RECIPIENTS
        return None

    def recipient_refused(self, connection: Connection | None, identity: str | None) -> None:
        """A ``RCPT TO`` was refused because of the address (an unknown mailbox, a bounce address
        that does not check out): counted against an unauthenticated session, once per recipient,
        for the whole connection (a new transaction or ``STARTTLS`` does not reset it).

        The recipient cap (:data:`REFUSE_RECIPIENTS`) is not such a refusal and is not counted: it
        says nothing about the address and costs no lookup, and a sender with a long recipient
        list meets it as a matter of course.
        """
        if connection is None or connection.exempt or identity is not None:
            return
        connection.refused += 1

    # -- bookkeeping ----------------------------------------------------------------------

    def _client(self, key: str, now: float) -> _Client:
        client = self._clients.get(key)
        if client is None:
            client = self._clients[key] = _Client()
            if len(self._clients) > self._max:
                self._evict()
        else:
            self._clients.move_to_end(key)
        client.last = now
        return client

    def _evict(self) -> None:
        """Drop the least recently seen client with no open connection (else the oldest)."""
        for key, client in self._clients.items():
            if client.open == 0:
                del self._clients[key]
                return
        self._clients.popitem(last=False)

    def _note(self, key: str | None, kind: str, now: float) -> None:
        """One INFO line per refusal kind per client per :data:`LOG_INTERVAL` (counts the rest)."""
        label = (key or "?", kind)
        with self._lock:
            last, suppressed = self._logged.get(label, (None, 0))
            if last is not None and now - last < LOG_INTERVAL:
                self._logged[label] = (last, suppressed + 1)
                return
            self._logged[label] = (now, 0)
            self._logged.move_to_end(label)
            while len(self._logged) > self._max:
                self._logged.popitem(last=False)
        log.info(
            "SMTP limit: refused %s for %s%s",
            kind,
            key,
            f" ({suppressed} similar refusals suppressed)" if suppressed else "",
        )

    def open_connections(self, ip: str) -> int:
        """Currently open connections of ``ip``'s key (tests, diagnostics)."""
        key = self.key_for(ip)
        client = self._clients.get(key) if key is not None else None
        return client.open if client is not None else 0


# --------------------------------------------------------------------------- #
# The aiosmtpd glue
# --------------------------------------------------------------------------- #


def admit_transport(
    guard: SmtpGuard, transport: asyncio.BaseTransport
) -> tuple[Connection, str | None]:
    """:meth:`SmtpGuard.admit` for the peer of ``transport``: ``(state, refusal)``.

    The transport is the first place the peer address is known. A limiter that fails must never
    take a listener down, so an error is logged and the connection is admitted unlimited.
    """
    try:
        peer = transport.get_extra_info("peername")
        local = transport.get_extra_info("sockname")
        ip = peer[0] if isinstance(peer, tuple) and peer else None
        local_ip = local[0] if isinstance(local, tuple) and local else None
        clientaddr.record("smtp", ip)
        return guard.admit(ip, local_ip)
    except Exception:  # noqa: BLE001 - a limiter bug must never take the listener down
        log.exception("SMTP limiter failed; admitting the connection unlimited")
        return Connection(key=None, exempt=True), None


class _GuardBudget:
    """The DATA ceilings of the guard (:class:`~.datastage.DataBudget`) for one connection."""

    def __init__(self, smtp: GuardedSMTP) -> None:
        self._smtp = smtp

    def reserve(self, size: int) -> bool:
        return self._smtp.guard.reserve_data(self._smtp.guard_conn, size)

    def release(self, size: int) -> None:
        self._smtp.guard.release_data(self._smtp.guard_conn, size)

    def timeout(self) -> float | None:
        connection = self._smtp.guard_conn
        if connection is None or connection.exempt:
            return None
        return self._smtp.guard.limits.data_timeout


class GuardedSMTP(ClosedPeerMixin, ThreadedAuthSMTP):
    """aiosmtpd's ``SMTP`` that asks :class:`SmtpGuard` before it greets.

    ``connection_made`` is the first moment the peer address is known. A refused connection gets
    its ``421`` written straight to the transport and is closed WITHOUT ever initialising
    aiosmtpd's session (so there is no greeting, no timeout handle, nothing to tear down).
    ``connection_made`` runs a second time for the TLS transport after ``STARTTLS``, and
    ``connection_lost`` can run twice on a failed handshake: both are handled, the connection is
    counted once and released once. The implicit-TLS listener admits on the raw TCP connection,
    before this object exists, and hands the state over (:meth:`adopt`): it is not admitted again.

    The event handler's ``handle_MAIL`` / ``handle_RCPT`` find the state in ``server.guard_conn``
    (a plain ``SMTP`` -- tests, or limits switched off -- has none and is never limited).

    A reply that ends the session (the ``421`` for too many refused recipients) is flagged on that
    state (``hang_up``), and :meth:`push` closes the transport right after writing it: aiosmtpd
    writes a hook's reply itself, so the hook cannot close first. Commands the client had already
    sent behind it are still read, but nothing more is written to the closing connection
    (:class:`~.diagnostics.ClosedPeerMixin` drops the replies), and a further ``RCPT TO`` meets the
    same ``421`` before any lookup is made.
    """

    def __init__(self, handler: Any, *, guard: SmtpGuard, **kwargs: Any) -> None:
        super().__init__(handler, **kwargs)
        self.guard = guard
        self.guard_conn: Connection | None = None
        self._guard_refused = False
        self.data_budget = _GuardBudget(self)

    def adopt(self, connection: Connection) -> None:
        """Take over a connection the guard admitted before this object was made.

        :meth:`connection_made` then finds the state in place and does not admit the connection a
        second time, and :meth:`connection_lost` releases it."""
        self.guard_conn = connection

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        if self.guard_conn is None and not self._guard_refused:
            connection, refusal = admit_transport(self.guard, transport)
            if refusal is not None:
                self._guard_refused = True
                if isinstance(transport, asyncio.WriteTransport):
                    transport.write(f"{refusal}\r\n".encode("ascii"))
                transport.close()
                return
            self.guard_conn = connection
        super().connection_made(transport)

    def connection_lost(self, error: Exception | None) -> None:
        if self._guard_refused:
            return  # never initialised: nothing of aiosmtpd's to tear down
        if self.guard_conn is not None:
            self.guard.release(self.guard_conn)
        super().connection_lost(error)

    async def push(self, status: Any) -> None:
        await super().push(status)
        connection = self.guard_conn
        if connection is not None and connection.hang_up and self.transport is not None:
            self.transport.close()


def guard_connection(server: object) -> Connection | None:
    """The guard state of the SMTP protocol object a handler hook was called with, or ``None``."""
    connection = getattr(server, "guard_conn", None)
    return connection if isinstance(connection, Connection) else None
