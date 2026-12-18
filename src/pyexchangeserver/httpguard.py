"""Client-IP derivation behind the reverse proxy, and auth-failure limiting for the HTTP endpoints.

EAS, EWS and POX Autodiscover can sit behind a reverse proxy (nginx): the TCP peer of every
request is the proxy's Docker-bridge address, so the per-source-IP
:class:`~pyexchangeserver.authlimit.AuthRateLimiter` cannot key on it. The proxy passes
the real client in ``X-Real-IP: $remote_addr`` and
``X-Forwarded-For: $proxy_add_x_forwarded_for`` (the incoming chain with the address
the proxy saw appended LAST). This module believes those headers **only** when the TCP
peer is a configured trusted proxy (``PYEXCHANGE_TRUSTED_PROXIES``) -- from any other
peer they are attacker-controlled input and are ignored.

The trusted range may also cover the host's own address: the box trusts the Docker bridge,
``172.17.0.0/16``, and the server listens on its gateway, ``172.17.0.1``. A process on the host
that connects to the listener arrives from that same address and is no proxy, so a peer that IS
the listener's own address is not believed either, whatever the range says.
Loopback is the exception: a proxy on the same host reaches the listener over it.

Direct TLS and standalone network listeners use the socket peer. Local development on
loopback without a proxy has no client IP to distinguish and leaves the guard inert.

Policy (see :meth:`HttpAuthGuard.attempt`)
------------------------------------------
* The guard wraps the credential check, so a blocked client IP is refused BEFORE any
  argon2 verification, with the ordinary 401 challenge (no new status, no body).
* Only a real credential FAILURE counts: an ``Authorization: Basic`` header that parsed
  and then did not verify (unknown / inactive user, wrong password). A request with no
  usable ``Authorization`` header is the normal first leg of Basic auth (Apple clients
  always send the challenge round-trip first) and is never a failure.
* A failure counts only when its credential is NEW for that client within the window
  (``authlimit``, "Distinct credentials"): a device retrying one stale saved password
  cannot trip the limit and lock out the household's other, correctly configured,
  devices behind the same public IP. Such a repeat is refused with the ordinary 401
  without a database lookup or an argon2 verification.
* A success clears that login's failures from the IP's counter and escalation, exactly as
  SMTP does (``authlimit``, "A success forgives only its own login"): the failures made
  against another login from the same IP stay. A hit in the verified-credential
  :class:`~pyexchangeserver.eas.auth.AuthCache` is a success.
* The credential checks of one client key run one at a time (:meth:`HttpAuthGuard.turn`),
  so each reads the block after the failure of the one before it was counted: guesses
  sent at once would otherwise all pass the block check before the first failure was
  recorded. A request that is not going to be checked (the block, a repeat of a bad
  credential, no credentials, a credential in the cache) does not wait.
* The limiter is the ONE instance ``__main__`` shares with SMTP, so switching
  protocol never yields a fresh budget.

The front door (at the end of this module): a request whose body is
:data:`HUGE_REQUEST_BYTES` or more reads it only when fewer than :data:`HUGE_REQUESTS_AT_ONCE` such
requests are in progress, that many turns for the whole process that EAS, EWS and the web share
(:func:`huge_request_turn`).
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import time
from collections.abc import AsyncIterator, Iterable, Iterator, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager, contextmanager, nullcontext
from functools import lru_cache
from typing import TYPE_CHECKING

from aiohttp import web

from . import clientaddr
from .eas.auth import AuthCache, AuthError, parse_basic_auth

if TYPE_CHECKING:
    from .accesslog import AccessRecord
    from .authlimit import AuthRateLimiter
    from .config import Config

log = logging.getLogger(__name__)

IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address
IPNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network


def parse_trusted_proxies(entries: Iterable[str]) -> tuple[IPNetwork, ...]:
    """Networks from ``Config.trusted_proxies`` entries (IPs or CIDRs).

    Unparseable entries are skipped: ``Config`` already names them for a startup
    warning, and skipping can only shrink the trusted set (the safe direction).
    """
    nets: list[IPNetwork] = []
    for entry in entries:
        try:
            nets.append(ipaddress.ip_network(entry.strip(), strict=False))
        except ValueError:
            continue
    return tuple(nets)


def _parse_ip(text: str, *, allow_zone: bool = False) -> IPAddress | None:
    """``text`` as an IP address (IPv4-mapped IPv6 folded to IPv4), or ``None``.

    Strict: anything that is not exactly one bare address (a port, a list, a hostname,
    ``unknown``, ``_hidden`` ...) is ``None``. Only a socket address (the peer, or the address
    it connected to) may carry a ``%zone``.
    """
    text = text.strip()
    if allow_zone:
        text = text.split("%", 1)[0]
    if not text:
        return None
    try:
        addr = ipaddress.ip_address(text)
    except ValueError:
        return None
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        return addr.ipv4_mapped
    return addr


def _in_any(addr: IPAddress, nets: Sequence[IPNetwork]) -> bool:
    # `in` across address families is simply False (never raises).
    return any(addr in net for net in nets)


@lru_cache(maxsize=64)
def _listener_ip(host: str) -> IPAddress | None:
    """The address a connection was made to (the ``host`` of a socket's local address).

    Cached: a server has a handful of listener addresses and every request asks for its own.
    """
    return _parse_ip(host, allow_zone=True)


def _is_own_address(request: web.Request, peer: IPAddress) -> bool:
    """Whether ``peer`` is the address the connection was made TO: the listener's own, so the
    "client" is a process on this host and not a proxy (a proxy has an address of its own).

    Loopback is left out, as in ``SmtpGuard.is_exempt`` (a proxy on the same host reaches the
    listener over it), and so is a connection whose local address is not known (a test double):
    nothing is withdrawn without a match to show for it.

    The address comes from the protocol, which aiohttp keeps for the life of the request like
    ``request.remote``; the transport is the fallback, and is gone once the client has hung up
    while the handler runs on (a request still waiting for its :meth:`HttpAuthGuard.turn`).
    """
    if peer.is_loopback:
        return False
    sockname = getattr(request.protocol, "sockname", None)
    if sockname is None and request.transport is not None:
        sockname = request.transport.get_extra_info("sockname")
    host = sockname[0] if isinstance(sockname, tuple) and sockname else None
    return isinstance(host, str) and _listener_ip(host) == peer


def client_ip(request: web.Request, trusted: Sequence[IPNetwork]) -> str | None:
    """The client address of ``request`` as a canonical string, or ``None`` if unknown.

    The TCP peer, unless the peer is in ``trusted`` -- then ``X-Real-IP`` when present
    and a bare IP address, else the LAST hop of ``X-Forwarded-For`` (the address the
    trusted proxy itself appended; hops before it are client-supplied), else the peer
    again (garbage is never believed). Headers from a peer that is not trusted are never
    read, and a peer is not trusted when it is the listener's own non-loopback address
    (:func:`_is_own_address`: a process on this host, not a proxy). ``None`` only when the
    peer itself is not an IP address (a UNIX socket).
    """
    peer = _parse_ip(request.remote or "", allow_zone=True)
    if peer is None:
        return None
    if not _in_any(peer, trusted) or _is_own_address(request, peer):
        return str(peer)
    real = request.headers.get("X-Real-IP")
    if real is not None:
        addr = _parse_ip(real)
        if addr is not None:
            return str(addr)
    forwarded = request.headers.getall("X-Forwarded-For", [])
    if forwarded:
        addr = _parse_ip(forwarded[-1].rsplit(",", 1)[-1])
        if addr is not None:
            return str(addr)
    return str(peer)


class HttpAuthGuard:
    """Per-client-IP auth-failure limiting for the EAS / EWS / Autodiscover handlers.

    ``HttpAuthGuard()`` (no trusted proxies) is the inert default every builder falls
    back to. With trusted proxies it derives the client IP (:func:`client_ip`), records
    it on the access-log record, and -- when a ``limiter`` is supplied -- applies it
    around the credential check (:meth:`attempt`, after its :meth:`turn`).
    """

    def __init__(
        self,
        limiter: AuthRateLimiter | None = None,
        trusted: Iterable[IPNetwork] = (),
        *,
        direct: bool = False,
    ) -> None:
        self._limiter = limiter
        self._trusted = tuple(trusted)
        # Direct mode: no proxy in front, the socket's peer IS the client. The guard
        # is on, keyed on the peer, and X-Real-IP / X-Forwarded-For are never read.
        self._direct = direct

    @classmethod
    def from_config(cls, config: Config, limiter: AuthRateLimiter) -> HttpAuthGuard:
        return cls(
            limiter, parse_trusted_proxies(config.trusted_proxies), direct=config.direct_client_ip
        )

    @property
    def enabled(self) -> bool:
        """True when the listener can derive a client IP or use its socket peer."""
        return self._direct or bool(self._trusted)

    def client_address(self, request: web.Request) -> str | None:
        """The client IP behind the trusted proxy, or ``None`` when no trusted proxy is
        configured (the only address available is then the proxy's own, which says nothing).

        For callers that only need to LOG or key on the address (the web UI's access log);
        credential checks go through :meth:`attempt`.
        """
        return self._client(request) if self.enabled else None

    def _client(self, request: web.Request) -> str | None:
        if self._direct:
            peer = _parse_ip(request.remote or "", allow_zone=True)
            if peer is not None:
                clientaddr.record("web", str(peer))
            return str(peer) if peer is not None else None
        return client_ip(request, self._trusted)

    @contextmanager
    def attempt(
        self, request: web.Request, record: AccessRecord, auth_header: str | None
    ) -> Iterator[None]:
        """Wrap ONE credential check; raises :class:`AuthError` up front if the client is blocked.

        ``with guard.attempt(request, record, auth_header): <check credentials>`` --
        the body raises :class:`AuthError` on a failure, which the handler already maps to
        its 401 challenge. A blocked client therefore gets that same 401, and the body
        (and its argon2 verification) never runs. Outcomes:

        * body completes -> that login's failures are cleared from the client's counter (a
          cache hit included, the failures against other logins stay) and every remembered
          failed fingerprint of that username is invalidated;
        * body raises ``AuthError`` and ``auth_header`` carried parseable Basic
          credentials -> one failure counted IF that credential is new for this
          client (a no-credentials challenge is not one; neither is a repeat, which
          never even reaches the body -- the same 401 with no lookup and no argon2);
        * anything else (cancellation, a server fault) -> nothing counted.

        A block that is rejected here is deliberately not counted again: failures logged
        while blocked would push the escalation ladder up on traffic that never reached
        the credential check.
        """
        if not self.enabled:
            yield
            return
        ip = self._client(request)
        record.ip = ip
        limiter = self._limiter
        if ip is None or limiter is None:
            yield
            return
        if limiter.blocked_for(ip) > 0:
            raise AuthError("rate limited")
        presented = parse_basic_auth(auth_header)
        credential = limiter.credential(*presented) if presented is not None else None
        if limiter.is_known_bad(ip, credential):
            # The same credential already failed from this client: the usual 401,
            # with no database lookup, no argon2 and no failure counted.
            raise AuthError("repeated bad credential")
        try:
            yield
        except AuthError:
            if credential is not None:
                limiter.record_failure(ip, credential)  # logs the WARNING when it trips a block
            raise
        else:
            limiter.record_success(ip, credential)

    @contextmanager
    def attempt_credentials(
        self,
        request: web.Request,
        record: AccessRecord,
        username: str,
        password: str,
        *,
        record_success: bool,
    ) -> Iterator[None]:
        """Wrap ONE credential check of the web UI's sign-in form: :meth:`attempt` for a
        username and password that did not come in an ``Authorization`` header.

        The same shared limiter, the same rules: a blocked client IP raises
        :class:`SignInBlockedError` before the body runs (so before any argon2 verification), a
        credential that already failed from this client raises :class:`SignInRefusedError` without
        counting, and a body that raises :class:`~pyexchangeserver.eas.auth.AuthError` (the web
        raises :class:`SignInRefusedError`) counts one failure when the credential is new for the
        client. A failed web sign-in therefore blocks the same IP on EAS, EWS, SMTP and the web.

        ``record_success`` says whether a body that completes clears the login's failures from the
        client's counter. The password step of a two-step sign-in passes ``False``: otherwise a
        correct password would wipe the login's failures before every code guess, and the success
        is recorded with :meth:`record_credentials_success` once the whole sign-in is done.
        """
        if not self.enabled:
            yield
            return
        ip = self._client(request)
        record.ip = ip
        limiter = self._limiter
        if ip is None or limiter is None:
            yield
            return
        if limiter.blocked_for(ip) > 0:
            raise SignInBlockedError("rate limited")
        credential = limiter.credential(username, password, web=True)
        if limiter.is_known_bad(ip, credential):
            raise SignInRefusedError("repeated bad credential")
        try:
            yield
        except AuthError:
            if credential is not None:
                limiter.record_failure(ip, credential)  # logs the WARNING when it trips a block
            raise
        else:
            if record_success:
                limiter.record_success(ip, credential)

    @asynccontextmanager
    async def turn(
        self, request: web.Request, auth_header: str | None, cache: AuthCache
    ) -> AsyncIterator[None]:
        """Wait for this request's turn to be checked, if it is going to be: the credential checks
        of one client key run one at a time (:meth:`AuthRateLimiter.turn`).

        ``async with guard.turn(request, auth_header, cache):`` around the
        ``with guard.attempt(...)`` block. That is entered after the wait, so it reads the block
        (and the repeated bad credentials) that the checks ahead of this one caused and refuses
        with the usual 401. Without the turn, N guesses sent at once from one address are all
        checked before the first failure is counted. A request that is not going
        to be checked does not wait: the guard is inert, the request carries no usable
        credentials, its client is blocked or its credential already failed (``attempt`` refuses
        it at once), or ``cache`` holds the credential (a signed-in client is not slowed by
        someone else's guesses).
        """
        limiter = self._limiter
        key = self.limiter_key(request)
        presented = parse_basic_auth(auth_header)
        if limiter is None or key is None or presented is None:
            yield
            return
        async with limiter.turn(
            key, limiter.credential(*presented), cached=cache.holds(*presented)
        ):
            yield

    def limiter_key(self, request: web.Request) -> str | None:
        """The key the shared limiter counts this request's client under (an IPv6 address by its
        /64, see :meth:`AuthRateLimiter.key_for`), or ``None`` when no limit applies to it (no
        trusted proxy, no limiter, the limiter off, or no client address).

        For the callers that run their credential checks one at a time per key (the web UI's
        sign-in, :meth:`turn`): the limiter's block is checked on arrival and the failure recorded
        only after the (queued) argon2 verification, so N simultaneous guesses would otherwise all
        pass the check.
        """
        limiter = self._limiter
        if not self.enabled or limiter is None or not limiter.enabled:
            return None
        ip = self._client(request)
        return None if ip is None else limiter.key_for(ip)

    def record_credentials_success(
        self, request: web.Request, record: AccessRecord, username: str
    ) -> None:
        """Count a completed web sign-in as a success (clear the login's failures from the IP's
        counter, forget the user's remembered bad passwords): the finish of a sign-in whose
        password step ran with ``record_success=False``."""
        if not self.enabled or self._limiter is None:
            return
        ip = self._client(request)
        record.ip = ip
        self._limiter.record_success(ip, self._limiter.credential(username, "", web=True))


class SignInRefusedError(AuthError):
    """A web sign-in that did not pass: the web's credential check raises it for a wrong
    username or password (it is an :class:`AuthError`, so :meth:`HttpAuthGuard.attempt_credentials`
    counts it), and the guard raises it for a repeat of a bad credential (not counted)."""


class SignInBlockedError(SignInRefusedError):
    """The client IP is blocked by the shared limiter; no credential was checked."""


# --------------------------------------------------------------------------------------------
# The front door: as many huge request bodies at once as there are large-send slots
# (two at a time)
# --------------------------------------------------------------------------------------------

#: A request whose body is at least this many bytes is HUGE: it reads its body only when fewer than
#: :data:`HUGE_REQUESTS_AT_ONCE` such requests are in progress. The size from which a message is
#: huge (``smtp.submission.HUGE_SEND_BYTES``: a test pins the two equal, and this module does not
#: import the send pipeline for it). A message that arrives in the request -- an EAS SendMail
#: carries it about once, an EWS CreateItem a third more (base64) -- and is huge always comes in a
#: body of this size. A send of something already stored (a draft, a forward) is a small request,
#: bounded by the large-send slots alone (``smtp.submission.large_message_slot``). The tests lower
#: this to a few KB; the front door reads it when a request arrives.
HUGE_REQUEST_BYTES = 16 * 1024 * 1024
#: How many huge request bodies are read, and worked on, at once: as many as there are large-send
#: slots (``smtp.submission.MAX_LARGE_SENDS``: a test pins the two equal). Two bodies of the
#: largest message are 124 MiB
#: (an EAS body of 62 MiB each; an EWS CreateItem's is a third more as base64, 64 MiB at its cap),
#: and a body is the first part of its send's own peak (227 MiB for the EAS SendMail of 61.6 MiB,
#: 292 MiB for SmartForward: the harness pass of 2026-10-28), so two requests let in peak at 0.44 to
#: 0.57 GiB, under the 0.75 GiB budget (one turn would not have
#: let a second huge send run at all). What a second place adds to the worst case is one body
#: waiting for a slot that two sends from elsewhere hold (SMTP, inbound, the web's Send, SendItem
#: take no turn): 62 MiB, so 0.69 GiB for the worst pair, a web Send and a rule's forward, against
#: 0.63 GiB with one place. Against ``MemoryHigh`` (1.5 GiB) the number of places changes nothing:
#: the service's cgroup also counts the page cache of what SQLite writes (553 to 661 MiB stood in
#: it after one send of 61.6 MiB, whose cgroup peak was 759 to 873 MiB; same pass), which comes with
#: the slots, not with the door (two sends from SMTP, SendItem or the web write as much), and is
#: reclaimed.
HUGE_REQUESTS_AT_ONCE = 2


def declared_body_size(request: web.BaseRequest) -> int | None:
    """How many bytes the body of ``request`` will have, as far as the request says: 0 when it has
    no body, its Content-Length when it has one, and ``None`` (not known) when the length on the
    wire is not what will be read -- a chunked body, which carries none, and a body with a
    Content-Encoding, which aiohttp inflates as it reads it (the Content-Length is then the
    compressed size, and a small one may come to the whole of ``client_max_size``).

    A request with no Content-Length and no Transfer-Encoding has no body at all, and 0 is right:
    there is nothing to wait for. (One that is sent with a body of unknown size takes the turn to
    read it and gives it back as soon as the body is in and small: :meth:`Turn.body_read`.)"""
    if not request.body_exists:
        return 0
    if request.headers.get("Content-Encoding", "identity").strip().lower() not in ("", "identity"):
        return None
    return request.content_length


class Turn:
    """The turn one request holds (what ``async with huge_request_turn(request) as turn`` gives),
    or an inert handle for a request that takes none (:data:`NO_TURN`).

    Given back ONCE, whichever comes first: :meth:`body_read` for a body that turned out small, or
    the end of the ``async with``. A second release does nothing; it must not free the hold of the
    request that has the place by then."""

    __slots__ = ("_door", "_gate", "_unknown")

    def __init__(
        self,
        gate: asyncio.Semaphore | None,
        *,
        unknown: bool,
        door: FrontDoor | None = None,
    ) -> None:
        self._gate = gate
        self._door = door
        #: The size of the body was not declared: the turn was taken for want of knowing.
        self._unknown = unknown

    @property
    def held(self) -> bool:
        """Whether this request still holds the turn."""
        return self._gate is not None

    def body_read(self, size: int) -> None:
        """The body is in, and is ``size`` bytes: call it right after reading the body.

        A request whose size was not declared (chunked, or compressed) took the turn only because
        nothing said how large its body would be. If it turned out under
        :data:`HUGE_REQUEST_BYTES` the turn goes back at once: a long poll sent so (an EAS Ping, an
        EWS GetStreamingEvents) has a body of a few dozen bytes and must not hold the turn for its
        whole wait, with every huge send behind it. A body declared huge, or an unknown one that
        turned out huge, keeps the turn to the end; so does a request that took none (nothing to
        give back)."""
        if self._unknown and size < HUGE_REQUEST_BYTES:
            self.release()

    def release(self) -> None:
        """Give the turn back, once. Later calls, and the end of the ``async with``, do nothing."""
        gate, self._gate = self._gate, None
        if gate is not None:
            gate.release()
            if self._door is not None:
                self._door.given_back(gate)


#: What a request that takes no turn is given: nothing is held, nothing to give back.
NO_TURN = Turn(None, unknown=False)


class FrontDoor:
    """The turns for a request body of :data:`HUGE_REQUEST_BYTES` or more: as many as there are
    large-send slots (:data:`HUGE_REQUESTS_AT_ONCE`).

    A request body is read into memory by the event loop before any worker takes it, and EAS
    decodes a second copy of it before the write lock, so several large sends waiting behind one
    can together pass the service's memory cap (a message of 61.6 MiB peaked at
    1.1 to 1.2 GiB on its own when it was all worked on inside the write transaction, 0.22 GiB
    when it is prepared before it). A request of that size therefore
    waits here, BEFORE its body is read, until fewer than that many such requests are in progress.
    Only the connection's own buffer of it is taken in the meantime: TCP pushes back on its client,
    and a reverse proxy buffers what it can. Requests under the size never come here.

    * Two turns for the whole process. EAS, EWS and the web
      run on one event loop and share the one instance, :data:`FRONT_DOOR`: at most that many huge
      bodies are being read or worked on at a time, whichever protocol they came by. With one turn
      a second huge send could never be inside its large-send slot beside the first: its body was
      not read until the first request was answered.
    * A turn is taken after the sign-in check (the web: after its session check), so a request
      that is refused is refused at once, and nothing is read for it, and it is held until the
      response is computed: the memory of a request is its body, the second copy and the work on
      them.
    * A request that waits simply waits; it is never refused. Waiting requests go in the order
      they came (an ``asyncio.Semaphore`` is first come, first served), and one that is cancelled
      while it waits gives its place up without losing anybody else's.
    * A request whose size was not declared takes a turn to read its body and gives it back as
      soon as the body is in and small (:meth:`Turn.body_read`); a huge one keeps it to the end.
    * The wait is on the event loop, as a suspended coroutine: it never takes a thread. The
      default executor has six workers on the 2-vCPU box, shared by every EAS and EWS request,
      their sign-in checks and inbound mail; a huge request that waited in one would starve them.

    Not thread-safe: the event loop only.
    """

    def __init__(self) -> None:
        self._gate: asyncio.Semaphore | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        #: Requests waiting for a turn.
        self.waiting = 0
        #: Requests holding one.
        self.holding = 0

    @property
    def in_progress(self) -> bool:
        """Whether a request holds a turn."""
        return self.holding > 0

    def _gate_here(self) -> asyncio.Semaphore:
        """The turns, made for the running event loop. An asyncio semaphore that has made a task
        wait is bound to its loop for good: a process has one loop, but a test run has one per
        test. The number of turns is read when they are made."""
        loop = asyncio.get_running_loop()
        if self._gate is None or self._loop is not loop:
            self._gate, self._loop = asyncio.Semaphore(max(1, HUGE_REQUESTS_AT_ONCE)), loop
            self.holding = 0  # (a turn the last loop left held is none of this one's)
        return self._gate

    def given_back(self, gate: asyncio.Semaphore) -> None:
        """A :class:`Turn` has released its place in ``gate``."""
        if gate is self._gate:
            self.holding -= 1

    @asynccontextmanager
    async def turn(self, size: int | None) -> AsyncIterator[Turn]:
        """Wait for a turn and hold it for the body of the ``async with``, whichever way that
        ends (the response, an error, the client going away, a cancellation), unless the
        :class:`Turn` it gives is let go sooner. ``size`` is the declared size of the body
        (``None``: not known, which is what :meth:`Turn.body_read` goes by), also for the log,
        which says by size only."""
        gate = self._gate_here()
        if gate.locked():
            started = time.monotonic()
            log.info("a request body of %s waits for the front-door turn", _described(size))
            self.waiting += 1
            try:
                await gate.acquire()
            finally:
                self.waiting -= 1
            log.info(
                "a request body of %s got the front-door turn after %.1f s",
                _described(size),
                time.monotonic() - started,
            )
        else:
            await gate.acquire()
        self.holding += 1
        turn = Turn(gate, unknown=size is None, door=self)
        try:
            yield turn
        finally:
            turn.release()


def _described(size: int | None) -> str:
    return "unknown size" if size is None else f"{size} bytes"


#: The process's turns (:class:`FrontDoor`). Tests that need a free door replace it.
FRONT_DOOR = FrontDoor()


def huge_request_turn(request: web.BaseRequest) -> AbstractAsyncContextManager[Turn]:
    """``async with huge_request_turn(request) as turn:`` around everything that reads the body of
    ``request`` and computes its response (see :class:`FrontDoor`); call ``turn.body_read(
    len(body))`` right after the body is read.

    A request whose body is known to be under :data:`HUGE_REQUEST_BYTES` takes no turn and does
    not wait (it is given :data:`NO_TURN`). A request whose body is that size or more takes a
    turn: it is first come, first served with the other such requests (:data:`HUGE_REQUESTS_AT_ONCE`
    of them are let in at once), and holds it until the ``async with`` ends. So does a request whose
    size is not known (:func:`declared_body_size`: no Content-Length, or a Content-Encoding), since
    nothing says how large its body will be; but as soon as its body is in and under the size,
    ``turn.body_read`` gives the turn back, so that a long poll sent chunked (an EAS Ping, an EWS
    GetStreamingEvents) does not hold it for its whole wait. A body of unknown size that turns out
    huge keeps it to the end.

    Call it after the credential or session check and before the first read of the body.
    """
    size = declared_body_size(request)
    if size is not None and size < HUGE_REQUEST_BYTES:
        return nullcontext(NO_TURN)
    return FRONT_DOOR.turn(size)
