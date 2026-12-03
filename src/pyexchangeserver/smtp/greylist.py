"""Greylisting: the inbound MX honours rspamd's request to defer.

What rspamd does
----------------
rspamd's greylist module (``/usr/share/rspamd/plugins/greylist.lua``) is *adaptive*: it only looks
at a message once the other filters scored it at or above the ``greylist`` action threshold (4 by
default). For such a message it keeps two Redis records -- a *meta* key (envelope sender, envelope
recipients, the client's network: IPv4 /19, IPv6 /64) and a *body* key (first 10 kB of the body,
the Subject, the recipients, the MIME From) -- and answers:

* no record yet: create both, answer ``action: "soft reject"`` with
  ``messages.smtp_message: "Try again later"``;
* a record younger than ``timeout`` (300 s): the same answer ("too early");
* a record older than that: the message passes, the records' expiry is renewed.

A message below the threshold is never greylisted, so well-behaved mail (valid SPF/DKIM, a
forward-confirmed PTR) is not delayed at all; the greylist band is the one that bots, cheap VPS
senders and mis-configured servers land in. rspamd cannot defer anything itself -- it only asks.

What this server does
---------------------
At the end of DATA, for an unauthenticated message from the internet whose verdict is one of
:data:`~pyexchangeserver.rspamd.DEFER_ACTIONS`, the reply is ``451 4.7.1 <rspamd's message>``
([RFC 6647]: greylisting is a 4xx at RCPT or DATA time; a real MTA keeps the message queued and
tries again, a fire-and-forget bot does not). Everything rspamd needs to recognise the retry is
what we already send it (``IP``, ``From``, ``Rcpt``; the retry carries the same body and Subject),
so nothing else is kept for rspamd. ``Queue-Id`` is not part of its keys.

What is NEVER deferred
----------------------
* authenticated submission (the handler returns before rspamd is even asked), user-to-user and
  server-generated mail (they never enter the SMTP handler);
* a client that is not a global address (loopback, private, link-local, documentation ranges):
  rspamd skips those itself, and a local tool must never be told to come back later;
* the null sender (``MAIL FROM:<>``): a bounce or an auto-reply about something one of our users
  sent -- the user is waiting for that news, and the sender is the remote MTA's own queue manager,
  which retries anyway. That includes the bounce of a message *we* forwarded, which arrives
  addressed to an SRS return path and must reach the original sender through us. Only the null
  sender may write to a return path (``smtp.inbound`` refuses anyone else), so a sender with an
  address gets no exemption for naming one;
* a sender one of the local recipients has already written to (a recipient of an item in a Sent
  folder): mail from a correspondent is not made to wait, whatever its score;
* anything when rspamd gave no usable answer (it fails open, as ever), or when the switch
  ``PYEXCHANGE_GREYLIST=0`` is off.

Never losing a message
----------------------
Two things could make a legitimate retry be deferred again and again until the sender's queue
gives up (typically after 4-5 days): rspamd's Redis being down (the plain ``greylist`` action then
comes back for every message in the band, no record can ever mature), and a sender whose retries
leave from a different network each time (a new triplet every time). So this server keeps its own
small :class:`DeferralLedger`, independent of rspamd and of the client's address: the first time a
given message (envelope sender, envelope recipients, a digest of the whole content) is deferred
the time is remembered, and the same message coming back ``min_wait`` (300 s, rspamd's own timeout)
or more later is accepted whatever rspamd still says. The ledger is in memory: a restart forgets
it, and the worst case is one more deferral.

Logging: one INFO line per deferral and per accepted retry, metadata only (never content).
"""

from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import logging
import time
from collections import OrderedDict
from collections.abc import Callable, Iterable
from email.utils import getaddresses

from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from ..content.headerguard import parse_headers
from ..rspamd import DEFAULT_DEFER_MESSAGE, SpamVerdict
from ..store import Folder, Item, Recipient, SpecialFolder, session_scope, user_by_address
from .duplicates import content_digest

log = logging.getLogger(__name__)

#: How long after the first deferral the same message is accepted regardless of rspamd (rspamd's
#: own greylist ``timeout``).
DEFAULT_MIN_WAIT = 300.0
#: A deferred message that never comes back is forgotten after this long (rspamd's ``expire``).
LEDGER_TTL = 86400.0
#: Bound on the number of messages remembered (oldest forgotten first).
LEDGER_MAX = 10_000


def greylistable_peer(ip: str | None) -> bool:
    """Whether ``ip`` is a client that may be told to come back later: a global address.

    Loopback, private, link-local and documentation ranges are the box's own tools and LAN
    devices (the monitor, a scanner, a test) -- never deferred. An unparseable or missing peer is
    not deferred either: with no address there is nothing a retry could be recognised by.
    """
    if not ip:
        return False
    try:
        address = ipaddress.ip_address(ip.split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    return address.is_global


def triplet_key(mail_from: str | None, rcpts: Iterable[str], digest: str) -> str:
    """The identity of one message for the ledger: envelope sender, envelope recipients (sorted,
    case-folded) and the digest of the whole content. Not the client's address."""
    material = "\0".join(
        [(mail_from or "").strip().lower(), *sorted(r.strip().lower() for r in rcpts), digest]
    )
    return hashlib.sha256(material.encode("utf-8", "surrogatepass")).hexdigest()


class DeferralLedger:
    """The messages this server has deferred, and when it first did (see the module docstring)."""

    def __init__(
        self,
        *,
        min_wait: float = DEFAULT_MIN_WAIT,
        ttl: float = LEDGER_TTL,
        max_entries: int = LEDGER_MAX,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._min_wait = min_wait
        self._ttl = ttl
        self._max = max(1, max_entries)
        self._clock = clock
        self._first: OrderedDict[str, float] = OrderedDict()

    def __len__(self) -> int:
        return len(self._first)

    def attempt(self, key: str) -> tuple[bool, float]:
        """Record one more attempt of ``key``: ``(defer, seconds since the first deferral)``.

        The first sight starts the clock and defers. Before ``min_wait`` has passed the message is
        still deferred (rspamd agrees); from then on it is accepted and forgotten."""
        now = self._clock()
        first = self._first.get(key)
        if first is not None and now - first > self._ttl:
            del self._first[key]
            first = None
        if first is None:
            self._first[key] = now
            while len(self._first) > self._max:
                self._first.popitem(last=False)
            return True, 0.0
        age = now - first
        if age >= self._min_wait:
            del self._first[key]
            return False, age
        return True, age


def _from_addresses(content: bytes) -> list[str]:
    """The addresses of the message's ``From`` header (lower-cased); empty if unreadable."""
    try:
        value = parse_headers(content)["from"]
        return [a.lower() for _, a in getaddresses([str(value)]) if a] if value else []
    except Exception:  # noqa: BLE001 - an unreadable header is simply no address
        return []


def is_correspondent(
    factory: sessionmaker[Session], rcpts: Iterable[str], senders: Iterable[str]
) -> bool:
    """Whether any local recipient has ever written to any of ``senders`` (an address that is a
    recipient of an item in that mailbox's Sent folder)."""
    wanted = {s.strip().lower() for s in senders if s and s.strip()}
    if not wanted:
        return False
    with session_scope(factory) as db:
        mailbox_ids: list[int] = []
        for address in rcpts:
            user = user_by_address(db, address)
            if user is not None and user.mailbox is not None:
                mailbox_ids.append(user.mailbox.id)
        if not mailbox_ids:
            return False
        found = db.scalar(
            select(Recipient.id)
            .join(Item, Recipient.item_id == Item.id)
            .join(Folder, Item.folder_id == Folder.id)
            .where(
                Folder.mailbox_id.in_(mailbox_ids),
                Folder.special_role == SpecialFolder.SENT.value,
                func.lower(Recipient.email_address).in_(wanted),
            )
            .limit(1)
        )
        return found is not None


def reply_text(message: str | None) -> str:
    """The SMTP reply that defers: ``451 4.7.1`` and rspamd's message ([RFC 3463] 4.7.1)."""
    return f"451 4.7.1 {message or DEFAULT_DEFER_MESSAGE}"


class Greylister:
    """Decides, for one unauthenticated inbound message, whether it is deferred (module doc)."""

    def __init__(
        self,
        factory: sessionmaker[Session],
        *,
        enabled: bool = True,
        min_wait: float = DEFAULT_MIN_WAIT,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._factory = factory
        self.enabled = enabled
        self.ledger = DeferralLedger(min_wait=min_wait, clock=clock)

    async def deferral(
        self,
        verdict: SpamVerdict,
        *,
        peer: object,
        peer_ip: str | None,
        mail_from: str | None,
        rcpts: list[str],
        content: bytes,
    ) -> str | None:
        """The ``451 4.7.1`` reply for this message, or ``None`` to go on and deliver it."""
        if not verdict.deferred:
            return None
        if not self.enabled:
            log.info(
                "rspamd asked to %s but greylisting is off (PYEXCHANGE_GREYLIST=0); delivering",
                verdict.action,
            )
            return None
        exempt = await self._exempt_reason(peer_ip, mail_from, rcpts, content)
        if exempt is not None:
            log.info(
                "%r greylisting skipped (%s): from=%r rcpts=%d", peer, exempt, mail_from, len(rcpts)
            )
            return None
        digest = await asyncio.to_thread(content_digest, content)
        defer, waited = self.ledger.attempt(triplet_key(mail_from, rcpts, digest))
        if not defer:
            log.info(
                "%r greylisting: retry accepted after %.0fs although rspamd still says %s: "
                "from=%r rcpts=%d size=%d",
                peer,
                waited,
                verdict.action,
                mail_from,
                len(rcpts),
                len(content),
            )
            return None
        log.info(
            "%r message deferred (greylist, %s): from=%r rcpts=%d size=%d score=%.2f waited=%.0fs",
            peer,
            verdict.action,
            mail_from,
            len(rcpts),
            len(content),
            verdict.score,
            waited,
        )
        return reply_text(verdict.message)

    async def _exempt_reason(
        self, peer_ip: str | None, mail_from: str | None, rcpts: list[str], content: bytes
    ) -> str | None:
        if not greylistable_peer(peer_ip):
            return "client is not a global address"
        if not mail_from:
            return "null sender"
        senders = [mail_from, *_from_addresses(content)]
        if await asyncio.to_thread(is_correspondent, self._factory, rcpts, senders):
            return "known correspondent"
        return None
