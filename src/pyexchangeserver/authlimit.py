"""Per-source-IP authentication failure limiter (SMTP and, behind a proxy, EAS/EWS).

Why it exists
-------------
Credential-accepting ``AUTH`` is exposed to the internet on ports 25/465/587,
and every attempt costs an argon2id
verification (``m=65536,t=3,p=4``). Unlimited attempts are both a
credential-stuffing path and a CPU/memory amplification vector. A stuffing bot
was observed probing ``AUTH LOGIN`` on port 25.

Policy (defaults; every number is tunable, see ``Config.auth_limit_*``)
-----------------------------------------------------------------------
Per **source IP**, sliding window, escalating block:

* 5 **distinct** failed credentials within 15 minutes -> that IP is blocked for
  15 minutes (see "Distinct credentials" below);
* its next offence -> 1 hour, then 6 hours, then 24 hours (the hard cap: the
  ladder never escalates past its last rung);
* a **successful** authentication from the IP clears that login's own failures
  and the escalation they earned, nobody else's (see "A success forgives only its
  own login" below).

The ACCOUNT is never locked. A per-account lockout would let any stranger take
the owner's mailbox offline just by guessing wrong passwords for it, which is
the failure mode this design exists to avoid. Per-IP instead means: a
mistyped password recovers on its own in minutes; a bot on a fixed IP
escalates to 24h; a bot rotating IPs gets only 5 tries per address; and
failures from IP A can never affect IP B.

The threshold is 5, not 3, because one client login attempt can produce TWO
failures (``smtplib`` tries ``AUTH PLAIN`` and, on failure, retries
``AUTH LOGIN``).

Distinct credentials, not attempts
----------------------------------
Counting raw attempts punishes the wrong party. Mail clients retry a rejected
saved password relentlessly (Mail polls every minute, Ping and Contacts/Calendar
sync keep reconnecting, a scan-to-email printer resends on every job), so after a
password change ONE stale device on a household's shared public IP trips the
threshold within minutes and blocks the IP -- and then the phone and laptop that
have the CORRECT password are refused too. They cannot succeed to reset the
counter while blocked, the user is prompted for a password that is fine, and the
stale device keeps re-escalating the block up to 24 hours.

So a failure counts toward the threshold (and the escalation) only when its
credential is NEW for that source key within the window. Repeating the same
wrong ``(username, password)`` is still rejected exactly like any bad login
(401 / 535 / NO) but adds nothing: a device stuck on one stale password can never
block anyone, while brute force -- which by definition tries DISTINCT guesses --
is limited exactly as before (a different password for the same user, or the
same password for a different user, is a new credential; credential stuffing is
not helped by the dedupe).

Mechanism: per tracked key, a bounded set (``MAX_FINGERPRINTS``, 32) of failed
credential fingerprints, ``HMAC-SHA256(per-process random key, user NUL
password)`` truncated to 16 bytes. Only that fingerprint is kept, in memory only
-- never the password, never the raw hash, never logged -- and the random key
means it is meaningless outside this process. The username is folded with
:func:`~pyexchangeserver.eas.auth.canonical_username` first, so ``Alice@x``,
``alice@x`` and ``x\\alice`` are one credential.

A repeat of a still-valid known-bad fingerprint also SKIPS the argon2
verification (and the user lookup): a stuck device costs one verification, not
one per retry. Because "known bad" must never outlive the truth, a fingerprint
stops being valid when (a) ANY successful authentication of that username
happens (from any source -- a password reset, a corrected typo, the right device
logging in), or (b) the window has passed since it was recorded; after either,
the next attempt is verified for real and counts as new if it fails again. The
residual cost is bounded by the window: if a password is reset to a value a stuck
device already failed with, and nobody authenticates as that user first, that
device is refused (without verification) for at most one window.

A success forgives only its own login
-------------------------------------
Every counted failure is filed under the *user tag* of the login it was made against:
the keyed fingerprint of the username as presented (:attr:`Credential.user`, folded as
above). It names the login, not the account behind it, so it needs no database read and
a login that names no account is tagged exactly like one that does. A successful
authentication clears from its key only the failures filed under its own tag, its own
remembered bad credentials and its own share of the escalation; what was tried against any
other login stays. Were a success to clear the key's whole record, an account holder could
put a login of their own after every fourth guess at someone else's password and never reach
the block, or wait a block out and have their own login take the ladder down again.

The escalation is attributed the same way. A block remembers the user tags of the failures
that set it off (``MAX_FINGERPRINTS`` at most per key), and a success forgives its own tag;
when none is left the level goes back to zero and a block still running ends. With one login
at fault, the household's case, the outcome is what it always was: its own success clears the
lot. A failure that names no login (credentials that are not UTF-8, a caller that cannot
fingerprint) belongs to none, and any success from the key clears it.

Scope: SMTP always; EAS / EWS / Autodiscover only behind a trusted proxy
------------------------------------------------------------------------
SMTP is wired unconditionally: its TCP peer is the real client.

EAS, EWS and POX Autodiscover can sit behind a reverse proxy (nginx), so their TCP peer
is always the Docker bridge address (172.17.0.1); keying the limiter on it would block
every web client as soon as any one of them failed. They are therefore limited ONLY when
``PYEXCHANGE_TRUSTED_PROXIES`` (``Config.trusted_proxies``) names the proxy: then
:mod:`pyexchangeserver.httpguard` derives the real client from ``X-Real-IP`` (else the
last ``X-Forwarded-For`` hop), believing those headers solely from a trusted peer, and
keys THIS limiter on it. **With ``PYEXCHANGE_TRUSTED_PROXIES`` unset (the default) the
web endpoints are NOT rate-limited at all** -- password guessing against
``/Microsoft-Server-ActiveSync``, ``/EWS/Exchange.asmx`` and Autodiscover is unlimited
and every attempt costs an argon2id verification -- and behave exactly as before. Do not
call this from the web handlers directly, and never key it on an un-derived peer
address: go through ``HttpAuthGuard``, which applies the same rules as SMTP (check
before argon2, only a real credential failure counts -- a request with no credentials,
the normal Basic challenge round-trip, does not -- a success clears its login's failures, a
cache hit counts as a success, and a blocked client gets the ordinary 401 challenge).

One shared instance (created in ``__main__``) serves SMTP and the web endpoints so
an attacker cannot get a fresh budget by switching protocol. The check happens BEFORE the
argon2 verification and a blocked attempt skips it entirely.

Design notes
------------
* Peers are keyed by :meth:`key_for`: IPv4 exact, IPv6 by /64 (a routed /64 is
  the standard end-site allocation; per-address keying would be trivially
  bypassable), IPv4-mapped IPv6 as the IPv4 address, zone IDs stripped,
  unparseable input by its raw string. It never raises.
* Time is ``time.monotonic()`` (injectable ``clock``), so a wall-clock
  adjustment can neither extend nor void a block.
* Thread-safe: one lock guards all state (callers span the event loop,
  and ``asyncio.to_thread`` workers). The one exception is the table of
  :meth:`~AuthRateLimiter.turn`, which belongs to the event loop.
* One check at a time per key: the block is read when a credential check
  starts and its failure is recorded when it ends, so guesses sent at once all
  pass the block before the first of them is counted, and "5 distinct
  failures" would only limit guesses sent one by one.
  :meth:`~AuthRateLimiter.turn` makes the checks of a key run one after the
  other, each reading the block after the one before it was recorded; an
  attempt that needs no check (blocked, known bad, or already verified and
  cached) does not wait for one.
* Bounded memory: expired entries are pruned, and at most ``max_tracked`` IPs
  are held. On overflow the least-recently-seen entry is evicted, preferring
  one that is not currently blocked (looked for among the oldest few); if
  every candidate is blocked the oldest goes. An attacker rotating addresses
  can therefore only churn the table by spending 5 failures per address, and
  can never grow it. An entry is forgotten once it has been quiet (no
  failure, no active block) for as long as the longest block, which is also
  how long escalation is remembered. Within an entry the failures held are
  those of one window; the bad-credential fingerprints and the offender tags
  are each capped at ``max_fingerprints``.
* Logging: one WARNING when a block is applied. Rejections while blocked, and
  repeats of a known-bad credential, are deliberately NOT logged (a
  log-flooding amplifier otherwise). Credentials are seen only to be reduced to
  a keyed fingerprint (above); nothing here ever stores or logs them.
"""

from __future__ import annotations

import asyncio
import hmac
import ipaddress
import logging
import os
import threading
import time
from collections import OrderedDict, deque
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from .eas.auth import canonical_username

if TYPE_CHECKING:
    from .config import Config

log = logging.getLogger(__name__)

DEFAULT_THRESHOLD = 5
DEFAULT_WINDOW = 900.0
DEFAULT_BLOCKS: tuple[float, ...] = (900.0, 3600.0, 21600.0, 86400.0)
DEFAULT_MAX_TRACKED = 10_000
#: IPv6 peers are keyed by this prefix length: a routed /64 is the standard
#: end-site allocation, so per-address keying would hand an attacker 2**64
#: fresh budgets. IPv4 is keyed exactly.
IPV6_PREFIX = 64
#: How many of the oldest entries eviction inspects looking for an unblocked one.
_EVICT_SCAN = 16
#: Failed-credential fingerprints remembered per tracked key (oldest evicted first).
#: Eviction can only make a repeat count again, never weaken the brute-force limit.
MAX_FINGERPRINTS = 32
#: Fingerprint length in bytes (truncated HMAC-SHA256).
FINGERPRINT_BYTES = 16
#: The user tag of a failure that names no login; every login's tag is FINGERPRINT_BYTES long.
NO_USER = b""


class Credential:
    """An opaque, keyed fingerprint of one ``(username, password)`` attempt.

    Built only by :meth:`AuthRateLimiter.credential`. Holds no password and no raw
    hash, only truncated HMACs under the limiter's per-process random key; its
    ``repr`` is redacted so it is safe in a stray log line.
    """

    __slots__ = ("fingerprint", "user")

    def __init__(self, fingerprint: bytes, user: bytes) -> None:
        self.fingerprint = fingerprint  # the (user, password) pair
        self.user = user  # the user alone: failures are filed under it, its success clears them

    def __repr__(self) -> str:
        return "Credential(<redacted>)"


@dataclass(slots=True)
class _Entry:
    #: (time, user tag) of each failure counted toward the threshold, oldest first.
    failures: deque[tuple[float, bytes]] = field(default_factory=deque)
    #: fingerprint -> (recorded at, user tag, event sequence); insertion order is
    #: time order, so the front is always the oldest.
    bad: OrderedDict[bytes, tuple[float, bytes, int]] = field(default_factory=OrderedDict)
    level: int = 0  # number of blocks applied so far (next block = blocks[level])
    blocked_until: float = 0.0
    last_activity: float = 0.0
    #: The user tags whose failures set off those blocks, oldest first (the keys of an ordered
    #: set), each until a success of its own forgives it. ``level`` is zero exactly when none is
    #: left.
    offenders: dict[bytes, None] = field(default_factory=dict)


@dataclass(slots=True)
class _KeyTurn:
    """The checks of one key: the lock they take one after the other, and how many are running
    or waiting for it."""

    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    holders: int = 0


class AuthRateLimiter:
    """Sliding-window, escalating per-IP failure limiter. See module docstring."""

    def __init__(
        self,
        *,
        enabled: bool = True,
        threshold: int = DEFAULT_THRESHOLD,
        window: float = DEFAULT_WINDOW,
        blocks: Sequence[float] = DEFAULT_BLOCKS,
        max_tracked: int = DEFAULT_MAX_TRACKED,
        ipv6_prefix: int = IPV6_PREFIX,
        max_fingerprints: int = MAX_FINGERPRINTS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.enabled = enabled
        self._threshold = max(1, threshold)
        self._window = window
        self._blocks = tuple(blocks) or DEFAULT_BLOCKS
        self._max = max(1, max_tracked)
        self._v6_prefix = min(128, max(1, ipv6_prefix))
        self._max_fingerprints = max(1, max_fingerprints)
        self._clock = clock
        self._lock = threading.Lock()
        self._entries: OrderedDict[str, _Entry] = OrderedDict()
        # Keyed fingerprints: the key lives in this process's memory only.
        self._fp_key = os.urandom(32)
        # Event counter ordering fingerprints against successes without clock ties,
        # and, per username, the (sequence, time) of its latest successful login.
        self._seq = 0
        self._user_success: OrderedDict[bytes, tuple[int, float]] = OrderedDict()
        # The keys with a check running or waiting (see :meth:`turn`); event-loop only.
        self._turns: dict[str, _KeyTurn] = {}

    @classmethod
    def from_config(cls, config: Config) -> AuthRateLimiter:
        return cls(
            enabled=config.auth_limit_enabled,
            threshold=config.auth_limit_threshold,
            window=config.auth_limit_window,
            blocks=config.auth_limit_blocks,
        )

    def key_for(self, ip: str) -> str:
        """Normalise a peer address to the limiter key. NEVER raises (it sits in
        front of authentication): IPv4 -> exact address; IPv4-mapped IPv6 -> the
        IPv4 address; IPv6 -> its /64 prefix (``2001:db8::/64``); a zone ID
        (``%eth0``) is stripped first; anything unparseable -> the raw string."""
        try:
            addr = ipaddress.ip_address(ip.split("%", 1)[0].strip())
            if isinstance(addr, ipaddress.IPv6Address):
                if addr.ipv4_mapped is not None:
                    return str(addr.ipv4_mapped)
                net = ipaddress.ip_network((addr, self._v6_prefix), strict=False)
                return str(net)
            return str(addr)
        except Exception:
            return str(ip)

    def credential(self, username: str, password: str) -> Credential | None:
        """The keyed fingerprint of one attempt (``None`` when the limiter is off).

        Compute it once per attempt and pass it to :meth:`is_known_bad`,
        :meth:`record_failure` and :meth:`record_success`. The username is
        canonicalised (case, ``domain\\local`` form) so spellings of one mailbox
        are one credential.
        """
        if not self.enabled:
            return None
        user = canonical_username(username).encode("utf-8", "surrogatepass")
        secret = password.encode("utf-8", "surrogatepass")
        user_tag = hmac.digest(self._fp_key, b"user\0" + user, "sha256")[:FINGERPRINT_BYTES]
        fingerprint = hmac.digest(self._fp_key, b"cred\0" + user + b"\0" + secret, "sha256")
        return Credential(fingerprint[:FINGERPRINT_BYTES], user_tag)

    def is_known_bad(self, ip: str | None, credential: Credential | None) -> bool:
        """True iff this exact credential already FAILED from this key and is still
        remembered (inside the window, no successful login of that user since).
        Call AFTER :meth:`blocked_for`; a True result means answer the usual
        failure WITHOUT verifying (no argon2, no user lookup) and WITHOUT calling
        :meth:`record_failure` -- a repeat counts for nothing."""
        if not self.enabled or not ip or credential is None:
            return False
        ip = self.key_for(ip)
        with self._lock:
            entry = self._entries.get(ip)
            return entry is not None and self._remembers(entry, credential, self._clock())

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)

    def blocked_for(self, ip: str | None) -> float:
        """Seconds the IP remains blocked (0.0 if it may attempt). Call BEFORE
        verifying credentials; a positive result means skip verification."""
        if not self.enabled or not ip:
            return 0.0
        ip = self.key_for(ip)
        with self._lock:
            now = self._clock()
            entry = self._entries.get(ip)
            if entry is None:
                return 0.0
            if entry.blocked_until > now:
                self._entries.move_to_end(ip)
                return entry.blocked_until - now
            if self._expired(entry, now):
                del self._entries[ip]
            return 0.0

    def record_failure(self, ip: str | None, credential: Credential | None = None) -> float:
        """Count a failed attempt. Returns the new block duration in seconds if
        this failure tripped a block, else 0.0.

        With a ``credential``, a failure only counts when that credential is NEW
        for the key (see "Distinct credentials" in the module docstring): a
        repeat of a remembered one returns 0.0 and changes nothing. Without one
        (callers that cannot fingerprint) every failure counts. A counted failure
        is filed under the credential's user tag, or under :data:`NO_USER` without
        one, for the success of that login to clear (see "A success forgives only
        its own login")."""
        if not self.enabled or not ip:
            return 0.0
        ip = self.key_for(ip)
        user = NO_USER if credential is None else credential.user
        with self._lock:
            now = self._clock()
            entry = self._entries.get(ip)
            if entry is None or self._expired(entry, now):
                entry = _Entry()
                self._entries[ip] = entry
            elif credential is not None and self._remembers(entry, credential, now):
                return 0.0
            self._entries.move_to_end(ip)
            entry.last_activity = now
            if credential is not None:
                self._remember(entry, credential, now)
            cutoff = now - self._window
            while entry.failures and entry.failures[0][0] <= cutoff:
                entry.failures.popleft()
            entry.failures.append((now, user))
            duration = 0.0
            if len(entry.failures) >= self._threshold and entry.blocked_until <= now:
                duration = self._blocks[min(entry.level, len(self._blocks) - 1)]
                entry.level += 1
                entry.blocked_until = now + duration
                self._blame(entry)
                entry.failures.clear()
            self._enforce_cap(now)
        if duration:
            log.warning("auth rate limit: blocking %s for %d seconds", ip, int(duration))
        return duration

    def record_success(self, ip: str | None, credential: Credential | None = None) -> None:
        """A successful authentication clears its own login's failures from the IP's record, and
        only that login's (see "A success forgives only its own login" in the module docstring):
        its counted failures, its remembered bad credentials and its share of the escalation. The
        escalation, and a block still running, end with the last share. Without a ``credential``
        the success names no login, so only the failures that name none are cleared.

        With a ``credential`` it also invalidates every remembered failed
        fingerprint of that USERNAME, from every source: the password just proved
        right (or was reset), so nothing "known bad" for that user can be trusted."""
        if not self.enabled:
            return
        with self._lock:
            if credential is not None:
                self._note_success(credential, self._clock())
            if ip:
                self._forgive(self.key_for(ip), NO_USER if credential is None else credential.user)

    @asynccontextmanager
    async def turn(
        self, ip: str | None, credential: Credential | None, *, cached: bool = False
    ) -> AsyncIterator[None]:
        """Wait for this client's turn to have ``credential`` checked, and keep it until the outcome
        is recorded: ``async with limiter.turn(ip, credential): <read the block, check, record>``.

        The checks of one key run one after the other, in the order they arrived. The block is read
        when a check starts and its failure is recorded when it ends, so checks that overlap all
        start before the first failure is counted: 24 wrong passwords sent at once were all
        verified where five sent one by one would have blocked the address. The
        caller therefore reads the block (:meth:`blocked_for`, :meth:`is_known_bad`) inside the
        turn, after the wait, and refuses an attempt whose block landed meanwhile like any other
        blocked one. Different keys do not wait for each other.

        Nothing waits that is not going to be checked: an attempt whose credential is ``cached``
        (verified lately, so the check is a lookup), one with no ``credential`` to check, one from a
        blocked key or with a credential already known to fail from it (the caller refuses those at
        once), and any attempt while the limiter is off. The wait is on the event loop and holds no
        thread and no database transaction.

        For coroutines of one event loop only, unlike the rest of the class. A key is in the table
        while a check of it runs or waits and is forgotten with the last, so the table is no
        bigger than the attempts in flight. The line is not bounded and nobody is turned away from
        it (the web's ``Turns`` answers the excess with a refusal, which here would refuse correct
        logins of devices that all start at once after a restart): it drains as fast as it is
        served, since after five distinct failures each attempt in it finds the block and ends.
        """
        if (
            not self.enabled
            or not ip
            or credential is None
            or cached
            or self.blocked_for(ip) > 0
            or self.is_known_bad(ip, credential)
        ):
            yield
            return
        key = self.key_for(ip)
        queue = self._turns.get(key)
        if queue is None:
            queue = self._turns[key] = _KeyTurn()
        queue.holders += 1
        try:
            async with queue.lock:
                yield
        finally:
            queue.holders -= 1
            if not queue.holders:
                del self._turns[key]

    def _blame(self, entry: _Entry) -> None:
        """Note the users whose failures set off the block just applied, until a success of their
        own forgives them. When the set is full the oldest are dropped, which forgives them."""
        for _, user in entry.failures:
            entry.offenders.pop(user, None)
            entry.offenders[user] = None
        while len(entry.offenders) > self._max_fingerprints:
            del entry.offenders[next(iter(entry.offenders))]

    def _forgive(self, key: str, user: bytes) -> None:
        """Take from ``key`` what ``user``'s login put there (and the failures that name no login):
        counted failures, remembered bad credentials and a share of the escalation. When no
        offender is left, the escalation and any block still running end and the record goes if
        it holds nothing else."""
        entry = self._entries.get(key)
        if entry is None:
            return
        gone = (user, NO_USER)
        kept = [failure for failure in entry.failures if failure[1] not in gone]
        entry.failures.clear()
        entry.failures.extend(kept)
        for fingerprint in [f for f, (_, tag, _) in entry.bad.items() if tag == user]:
            del entry.bad[fingerprint]
        for tag in gone:
            entry.offenders.pop(tag, None)
        if not entry.offenders:
            entry.level = 0
            entry.blocked_until = 0.0
            if not entry.failures and not entry.bad:
                del self._entries[key]

    def _remembers(self, entry: _Entry, credential: Credential, now: float) -> bool:
        """Whether ``entry`` holds a still-valid failed fingerprint for ``credential``.
        Drops it first if it has outlived the window or a later success of its user."""
        found = entry.bad.get(credential.fingerprint)
        if found is None:
            return False
        recorded, user, seq = found
        success = self._user_success.get(user)
        if recorded <= now - self._window or (success is not None and success[0] > seq):
            del entry.bad[credential.fingerprint]
            return False
        return True

    def _remember(self, entry: _Entry, credential: Credential, now: float) -> None:
        self._seq += 1
        entry.bad[credential.fingerprint] = (now, credential.user, self._seq)
        cutoff = now - self._window
        while entry.bad and (
            len(entry.bad) > self._max_fingerprints or next(iter(entry.bad.values()))[0] <= cutoff
        ):
            entry.bad.popitem(last=False)

    def _note_success(self, credential: Credential, now: float) -> None:
        self._seq += 1
        self._user_success[credential.user] = (self._seq, now)
        self._user_success.move_to_end(credential.user)
        if len(self._user_success) > self._max:
            # A success marker older than the window can no longer invalidate
            # anything (every fingerprint it could cover has expired itself).
            cutoff = now - self._window
            for user in [u for u, (_, t) in self._user_success.items() if t <= cutoff]:
                del self._user_success[user]
            while len(self._user_success) > self._max:
                self._user_success.popitem(last=False)

    def _expired(self, entry: _Entry, now: float) -> bool:
        quiet_for = max(self._blocks)
        return now >= max(entry.blocked_until, entry.last_activity) + quiet_for

    def _enforce_cap(self, now: float) -> None:
        if len(self._entries) <= self._max:
            return
        for key in [k for k, e in self._entries.items() if self._expired(e, now)]:
            del self._entries[key]
        while len(self._entries) > self._max:
            victim = None
            for i, (key, entry) in enumerate(self._entries.items()):
                if i >= _EVICT_SCAN:
                    break
                if entry.blocked_until <= now:
                    victim = key
                    break
            if victim is None:
                victim = next(iter(self._entries))
            del self._entries[victim]
