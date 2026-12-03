"""Refusing a HELO / EHLO that claims to be this server.

RFC 5321 section 4.1.4 says a server MAY check that the name in EHLO matches the client's address,
but MUST NOT refuse a message on that basis, and the real world is full of honest servers whose
HELO is wrong (a bare ``localhost``, a LAN name, another tenant's name). So this server refuses
NOTHING for a missing PTR, a PTR that does not forward-confirm, a dynamic-looking PTR, a HELO that
is not a FQDN or does not match the PTR: those are scored, not refused, by rspamd's ``hfilter``
module, which already receives ``Helo`` and ``Hostname`` for every message
(:mod:`pyexchangeserver.rspamd`) -- ``HFILTER_HELO_*`` (not a FQDN, bare IP, ``.local`` /
``.lan`` names, a name that resolves to another address), ``HFILTER_HOSTNAME_*`` (dynamic / DSL /
NAT-looking PTR), ``HFILTER_HOSTNAME_UNKNOWN`` (no name at all) and ``RDNS_NONE`` (no PTR); see
``docs/operations.md`` for the weights.

The one thing worth a hard ``550 5.7.1`` is the classic forgery: a client that opens with
*our* name -- this server's host name, a mail domain it serves, or its own IP address literal --
from an address that is not ours. No legitimate server says that (Postfix's
``reject_unknown_helo_hostname`` / Exim's ``helo_verify_hosts`` family and every spam filter treat
it as the same tell), and the people it fools are rules and humans that trust "mail from ourselves".
It is refused at ``MAIL FROM`` (not at EHLO) and only for sessions that have NOT authenticated: a
scan-to-email device or a mail client may call itself anything it likes once it has proved who it
is, and the EHLO comes before AUTH.

A claim is not a forgery when the client is demonstrably us: its address is this connection's own
local address (the monitor reaching ``mail.<domain>``), loopback or another non-global address, or
its forward-confirmed reverse name is the name claimed (or a host under the domain claimed).
A client listed in ``PYEXCHANGE_SMTP_LIMIT_EXEMPT`` (the owner's trusted addresses) is not judged
either. ``PYEXCHANGE_HELO_FORGERY_REJECT=0`` switches the whole check off, and
``PYEXCHANGE_HELO_OWN_NAMES`` adds identities (host names, domains, address literals) to the
ones derived from the configuration and from the domains of the local users' addresses.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import re
import time
from collections.abc import Callable
from typing import TYPE_CHECKING

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from ..rspamd import forward_confirmed_rdns
from ..store import User, UserAddress, session_scope

if TYPE_CHECKING:
    from ..config import Config

log = logging.getLogger(__name__)

#: ``550 5.7.1`` (RFC 3463: delivery not authorized, message refused). Nothing the client typed is
#: echoed: the argument is whatever bytes it chose.
FORGED_HELO_REPLY = "550 5.7.1 Your HELO/EHLO name claims to be this server; refused"
#: How long the set of local mail domains is reused before it is read again.
DOMAIN_TTL = 60.0

_IPV6_TAG = re.compile(r"^ipv6:", re.IGNORECASE)


def normalize_helo(
    helo: str | None,
) -> tuple[str | None, ipaddress.IPv4Address | ipaddress.IPv6Address | None]:
    """``(name, address)`` of a HELO / EHLO argument: a host name lower-cased without its trailing
    dot, or the address of an address literal (``[192.0.2.1]``, ``[IPv6:2001:db8::1]``)."""
    text = (helo or "").strip()
    if not text:
        return None, None
    if text.startswith("[") and text.endswith("]"):
        inner = _IPV6_TAG.sub("", text[1:-1].strip())
        try:
            return None, ipaddress.ip_address(inner)
        except ValueError:
            return None, None
    return text.lower().rstrip("."), None


def _as_ip(text: str | None) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    if not text:
        return None
    try:
        address = ipaddress.ip_address(text.split("%", 1)[0].strip())
    except ValueError:
        return None
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        return address.ipv4_mapped
    return address


def foreign(peer: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Whether ``peer`` is a client out on the internet (a global address) -- the only kind a
    forged claim to be this server is held against. Loopback, LAN and documentation ranges are
    this box's own tools and devices. (A module-level function so tests can widen it.)"""
    return peer.is_global


def local_address(server: object) -> str | None:
    """The address the client connected TO (this server's own), from the aiosmtpd protocol object
    a handler hook receives; ``None`` when there is no transport (tests)."""
    try:
        transport = getattr(server, "transport", None)
        sock = transport.get_extra_info("sockname") if transport is not None else None
        return sock[0] if isinstance(sock, tuple) and sock else None
    except Exception:  # noqa: BLE001 - a diagnostic lookup must never break a session
        return None


class HeloGuard:
    """Decides whether a session's HELO / EHLO name is a forgery of this server's identity."""

    def __init__(
        self,
        factory: sessionmaker[Session],
        config: Config,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._factory = factory
        self._clock = clock
        names: set[str] = set()
        ips: set[ipaddress.IPv4Address | ipaddress.IPv6Address] = set()
        for configured in (
            config.helo_name,
            config.authserv_id,
            config.srs_domain,
            config.dkim_domain,
            *config.helo_own_names,
        ):
            if not configured:
                continue
            name, literal = normalize_helo(configured)
            address = literal or _as_ip(name)
            if address is not None:
                ips.add(address)
            elif name:
                names.add(name)
        source = _as_ip(config.outbound_source_ip)
        if source is not None:
            ips.add(source)
        self._names = frozenset(names)
        self._ips = frozenset(ips)
        #: the clients the owner listed as trusted (`PYEXCHANGE_SMTP_LIMIT_EXEMPT`) are not judged
        #: by their greeting either
        self._trusted = tuple(
            ipaddress.ip_network(n, strict=False) for n in config.smtp_limit_exempt
        )
        self._domains: frozenset[str] = frozenset()
        self._domains_at: float | None = None

    async def forged(
        self, helo: str | None, peer_ip: str | None, local_ip: str | None
    ) -> str | None:
        """What the HELO claims to be (``"host name"``, ``"mail domain"`` or ``"address"``) when
        that is this server and the client is not; ``None`` for everything else."""
        name, literal = normalize_helo(helo)
        if name is None and literal is None:
            return None
        peer = _as_ip(peer_ip)
        if peer is None or not foreign(peer):
            return None
        local = _as_ip(local_ip)
        if peer == local or peer in self._ips:
            return None  # the client is this server
        if any(peer in net for net in self._trusted if net.version == peer.version):
            return None  # a client the owner vouched for
        claim = await self._claim(name, literal, local)
        if claim is None:
            return None
        if name is not None and peer_ip is not None:
            confirmed = await forward_confirmed_rdns(peer_ip)
            if confirmed is not None and (confirmed == name or confirmed.endswith("." + name)):
                return (
                    None  # its own reverse name says it IS that host (or lives under that domain)
                )
        return claim

    async def _claim(
        self,
        name: str | None,
        literal: ipaddress.IPv4Address | ipaddress.IPv6Address | None,
        local: ipaddress.IPv4Address | ipaddress.IPv6Address | None,
    ) -> str | None:
        if literal is not None:
            if isinstance(literal, ipaddress.IPv6Address) and literal.ipv4_mapped is not None:
                literal = literal.ipv4_mapped
            return "address" if literal == local or literal in self._ips else None
        assert name is not None
        if name in self._names:
            return "host name"
        if name in await self._local_domains():
            return "mail domain"
        return None

    async def _local_domains(self) -> frozenset[str]:
        now = self._clock()
        if self._domains_at is None or now - self._domains_at > DOMAIN_TTL:
            self._domains = await asyncio.to_thread(self._read_domains)
            self._domains_at = now
        return self._domains

    def _read_domains(self) -> frozenset[str]:
        domains: set[str] = set()
        with session_scope(self._factory) as db:
            addresses = [
                *db.scalars(select(User.primary_address)),
                *db.scalars(select(UserAddress.address)),
            ]
        for address in addresses:
            _, _, domain = address.rpartition("@")
            if domain:
                domains.add(domain.lower().rstrip("."))
        return frozenset(domains)
