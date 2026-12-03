"""Authenticated submission (MSA) — RFC 6409 message submission over SMTP AUTH.

Standard mail clients that do not speak EAS or EWS send through SMTP. This is the
Mail Submission Agent: two authenticated SMTP listeners that share the argon2
credential store (the same one EAS/EWS use) and the durable
:func:`~pyexchangeserver.smtp.submission.submit` pipeline, so such a client's send
lands in exactly the same outbound queue as an EAS SendMail.

Two listener roles, wired in ``__main__``:

* **submission (the 587 role)** — cleartext connect, STARTTLS upgrade, then
  AUTH. Built with ``tls_context`` and ``auth_require_tls=True`` so aiosmtpd
  advertises (and permits) AUTH only once the session is encrypted (RFC 4954
  §5): credentials never cross the wire in clear.
* **implicit TLS (the 465 role)** — the socket is TLS from the first byte. It is
  bound as plain TCP and :class:`ImplicitTLSListener` upgrades each connection
  itself (``loop.start_tls``), after the connection guard and the cap on
  handshakes in progress have let it in: ``loop.create_server(ssl=...)`` builds
  the TLS layer (about 300 KiB) for every client before anything can count it,
  and waits a minute for a handshake. aiosmtpd's own STARTTLS machinery is unused,
  so its ``_tls_protocol`` would stay ``None`` and EHLO would never advertise
  AUTH (538). ``ImplicitTLSMixin`` sets it on connect when the transport really
  is TLS, so ``auth_require_tls=True`` holds here as well (no false aiosmtpd
  "AUTH without TLS" warning); no ``tls_context`` is passed. RFC 8314 blesses
  implicit TLS for submission.

Both roles take a message of up to 48 MiB (:data:`~.datastage.MSA_DATA_SIZE_LIMIT`), where the MX
listener on port 25 takes 32 MiB.

Both roles set ``auth_required=True``: an unauthenticated ``MAIL FROM`` is
refused 530 before the transaction is accepted — this is a submission agent for
known users, never an open relay. Beyond authentication, two originator gates
apply: the envelope ``MAIL FROM`` must resolve to the authenticated user or one
of their aliases (else 553 5.7.1), and the header ``From`` runs through the same
:func:`~pyexchangeserver.smtp.submission.enforce_send_identity` gate the EAS
submit path uses, so an authenticated client cannot emit mail (DKIM-signed
downstream) as another identity.
"""

from __future__ import annotations

import asyncio
import logging
import ssl
import time
from collections.abc import Callable
from typing import Any

from aiosmtpd.smtp import SMTP, Envelope
from aiosmtpd.smtp import Session as SmtpSession
from sqlalchemy.orm import Session, sessionmaker

from ..authlimit import AuthRateLimiter
from ..content.headerguard import DEFAULT_LIMITS, HeaderLimits
from ..content.mime import straighten_headers_off_the_loop
from ..eas.auth import AuthCache
from ..slotsteps import run_steps
from .auth import (
    Handoff,
    SmtpAuthenticator,
    log_accepted,
    read_and_check,
    sender_authorized,
    submit_as_steps,
)
from .datastage import MSA_DATA_SIZE_LIMIT
from .diagnostics import SMTP_IDENT, ImplicitTLSMixin, QuietSMTP, SessionExceptionLogging
from .limits import (
    LOG_INTERVAL,
    MAX_TLS_HANDSHAKES,
    TLS_HANDSHAKE_TIMEOUT,
    Connection,
    GuardedSMTP,
    SmtpGuard,
    admit_transport,
    guard_connection,
)

log = logging.getLogger(__name__)


class MsaHandler(SessionExceptionLogging):
    """aiosmtpd handler for authenticated submission (both listener roles)."""

    def __init__(
        self,
        factory: sessionmaker[Session],
        *,
        auth_cache: AuthCache | None = None,
        limiter: AuthRateLimiter | None = None,
        header_limits: HeaderLimits = DEFAULT_LIMITS,
        guard: SmtpGuard | None = None,
        read_factory: sessionmaker[Session] | None = None,
    ) -> None:
        self._factory = factory
        #: The read-only session factory a submission looks its submitter up through before it
        #: prepares the message (:func:`~pyexchangeserver.smtp.auth.submit_as`); ``None`` reads
        #: through ``factory``, as before.
        self._read_factory = read_factory
        #: What the sign-in check and the MAIL FROM gate read through: they only read, so with a
        #: read factory neither asks for the database's one write lock; without, ``factory``.
        self._reader = read_factory if read_factory is not None else factory
        #: Connection / message rate limits (`smtp.limits`); ``None`` = unlimited, as before.
        self.guard = guard
        #: What the header block of a submitted message may not exceed (``552 5.3.4`` at DATA).
        self._header_limits = header_limits
        # The AUTH PLAIN/LOGIN implementation lives in smtp/auth.py so the
        # port-25 listener shares it (and, via `auth_cache`, the same
        # verified-credential cache) instead of duplicating it.
        self.authenticate = SmtpAuthenticator(self._reader, auth_cache=auth_cache, limiter=limiter)

    async def handle_MAIL(  # noqa: N802 - aiosmtpd hook name
        self,
        server: SMTP,
        session: SmtpSession,
        envelope: Envelope,
        address: str,
        mail_options: list[str],
    ) -> str:
        # auth_required=True guarantees the session is authenticated before this
        # hook runs, so session.auth_data (the authenticated primary address) is
        # set. The envelope reverse-path must be one the authenticated user owns
        # — its primary address or an alias, canonicalized through
        # user_by_address (never raw string equality) — else 553 5.7.1
        # ([RFC 6409] §6.1: the MSA may reject an unauthorized reverse-path).
        identity = session.auth_data
        assert isinstance(identity, str)  # auth_required + our authenticator set it
        if self.guard is not None:
            refusal = self.guard.start_message(guard_connection(server), identity)
            if refusal is not None:
                return refusal
        if not await asyncio.to_thread(sender_authorized, self._reader, identity, address):
            return f"553 5.7.1 <{address}>: sender not owned by authenticated user"
        envelope.mail_from = address
        envelope.mail_options.extend(mail_options)
        return "250 OK"

    async def handle_RCPT(  # noqa: N802 - aiosmtpd hook name
        self,
        server: SMTP,
        session: SmtpSession,
        envelope: Envelope,
        address: str,
        rcpt_options: list[str],
    ) -> str:
        # A submission agent for an authenticated user relays to any recipient
        # (unlike the inbound MX, which accepts local only). The envelope RCPT TO
        # list is authoritative for delivery — see handle_DATA.
        if self.guard is not None:
            refusal = self.guard.check_recipient(
                guard_connection(server), session.auth_data, len(envelope.rcpt_tos)
            )
            if refusal is not None:
                return refusal
        envelope.rcpt_tos.append(address)
        envelope.rcpt_options.extend(rcpt_options)
        return "250 OK"

    async def handle_DATA(  # noqa: N802 - aiosmtpd hook name
        self, server: SMTP, session: SmtpSession, envelope: Envelope
    ) -> str:
        identity = session.auth_data
        assert isinstance(identity, str)  # auth_required + our authenticator set it
        content = envelope.content
        if isinstance(content, str):
            content = content.encode("utf-8")
        assert content is not None  # aiosmtpd only calls handle_DATA with a body
        # Every header block of the message (its own, a part's, an embedded message's) is written as
        # the parser reads it before anything reads the message, so that the checks, the identity
        # gate and the envelope read the header blocks the recipients' clients read.
        # Off the event loop, on a thread of its own (not a worker of the
        # default executor, which the reading that follows does not need either): it
        # walks the structure of a message of megabytes.
        content = await straighten_headers_off_the_loop(content, self._header_limits)
        refusal, reading = await read_and_check(
            session, envelope, content, self._header_limits, "msa"
        )
        if refusal is not None:
            return refusal
        # The submission's worker takes the message and nothing here keeps it: it lets go of it once
        # the send has committed, in its slot, which frees it only if the envelope and this frame
        # hold no reference. Nothing reads the envelope's content after a hook returns;
        # `log_accepted` is given the size, taken here.
        size = len(content)
        handoff = Handoff(content, reading)
        del reading
        content = b""
        envelope.content = None
        envelope.original_content = None
        # (a large message waits for its slot here, on the event loop, with no worker held: item
        # 2-26; the worker runs the submission when the slot is the message's)
        await run_steps(
            submit_as_steps,
            self._factory,
            identity,
            handoff,
            list(envelope.rcpt_tos),
            read_factory=self._read_factory,
        )
        log_accepted(session, envelope, None, "submission", size=size)
        return "250 Message accepted for delivery"


class _ImplicitTLSSMTP(ImplicitTLSMixin, QuietSMTP):
    """The 465 role, unguarded: aiosmtpd told the socket is already TLS."""


class _ImplicitTLSGuardedSMTP(ImplicitTLSMixin, GuardedSMTP):
    """The 465 role, rate-limited: aiosmtpd told the socket is already TLS."""


def _smtp(
    handler: MsaHandler,
    *,
    implicit_tls: bool = False,
    hostname: str | None = None,
    **kwargs: Any,
) -> SMTP:
    """The protocol object for one connection: rate-limited (``GuardedSMTP``) when the handler
    carries a guard, plain aiosmtpd otherwise. Both tolerate a peer hanging up mid-response;
    ``implicit_tls`` adds the 465 role's "this socket is already TLS" knowledge.

    ``hostname`` is the name the greeting and EHLO carry (``None``: aiosmtpd's own, the machine's
    FQDN). The greeting's text after it is always the bare :data:`~.diagnostics.SMTP_IDENT`, never
    aiosmtpd's own library name and version.

    Every class built here takes a message of :data:`~.datastage.MSA_DATA_SIZE_LIMIT` (48 MiB:
    aiosmtpd's ``data_size_limit``, and the ``SIZE`` the EHLO advertises), on both roles, guarded or
    not. A caller may pass its own ``data_size_limit``."""
    kwargs.setdefault("data_size_limit", MSA_DATA_SIZE_LIMIT)
    if handler.guard is not None:
        cls = _ImplicitTLSGuardedSMTP if implicit_tls else GuardedSMTP
        return cls(handler, guard=handler.guard, hostname=hostname, ident=SMTP_IDENT, **kwargs)
    return (_ImplicitTLSSMTP if implicit_tls else QuietSMTP)(
        handler, hostname=hostname, ident=SMTP_IDENT, **kwargs
    )


def submission_smtp_factory(
    handler: MsaHandler, tls_context: ssl.SSLContext, *, hostname: str | None = None
) -> Callable[[], SMTP]:
    """Protocol factory for the STARTTLS submission listener (the 587 role).

    ``tls_context`` enables aiosmtpd's STARTTLS; ``auth_require_tls=True`` gates
    AUTH behind the upgrade (RFC 4954 §5). ``auth_required=True`` refuses an
    unauthenticated MAIL FROM with 530 — never an open relay. ``hostname`` is the name the
    greeting and EHLO carry (see :func:`_smtp`).
    """
    return lambda: _smtp(
        handler,
        hostname=hostname,
        tls_context=tls_context,
        authenticator=handler.authenticate,
        auth_required=True,
        auth_require_tls=True,
    )


def implicit_tls_smtp_factory(
    handler: MsaHandler, *, hostname: str | None = None
) -> Callable[[], SMTP]:
    """Protocol factory for the SMTP object of an implicit-TLS submission connection (the 465 role).

    Its ``connection_made`` is called on a transport that is already TLS: the one
    :class:`ImplicitTLSListener` gets from ``loop.start_tls`` (production), or the
    one ``loop.create_server(ssl=...)`` makes (the tests).
    aiosmtpd's own ``_tls_protocol`` would stay ``None``, so the protocol classes
    (:class:`ImplicitTLSMixin`) set it in ``connection_made`` when the transport
    really is TLS. ``auth_require_tls=True`` therefore holds here too: AUTH is
    advertised and accepted only over that TLS socket, and refused 538 on any
    transport that is not (NO ``tls_context`` is passed, so there is no STARTTLS).
    Still ``auth_required=True``: an unauthenticated MAIL FROM is refused 530. ``hostname`` is
    the name the greeting and EHLO carry (see :func:`_smtp`).
    """
    return lambda: _smtp(
        handler,
        implicit_tls=True,
        hostname=hostname,
        authenticator=handler.authenticate,
        auth_required=True,
        auth_require_tls=True,
    )


class ImplicitTLSListener:
    """The protocol factory of the implicit-TLS listener (the 465 role), bound as plain TCP.

    ``loop.create_server(listener, host=..., port=...)`` is called WITHOUT ``ssl=``. With ``ssl=``
    asyncio builds the TLS layer (a 256 KiB buffer and the SSL object, about 300 KiB resident) for
    every accepted socket and gives a client 60 s to start a handshake, while the connection guard
    (:class:`~.limits.GuardedSMTP`) sees a connection only once that handshake is over: a client
    that never speaks was neither counted nor cut off. A connection here
    goes through four steps instead:

    1. the guard admits it on the raw socket, by address, before any TLS state exists (a refused
       connection is closed without a reply: nothing can be said to it before TLS);
    2. at most :data:`~.limits.MAX_TLS_HANDSHAKES` connections may be in their handshake at once,
       whatever their addresses (the per-address limit alone is sidestepped by a routed IPv6
       /48), and one over the cap is closed the same way;
    3. ``loop.start_tls`` runs the handshake, for at most :data:`~.limits.TLS_HANDSHAKE_TIMEOUT`
       seconds, on the process's one ``tls_context``, which the hourly certificate reload
       (``tlsreload``) renews for new handshakes as it does for 25 and 587;
    4. the SMTP object is made on the TLS transport and takes over the admitted connection
       (:meth:`~.limits.GuardedSMTP.adopt`), so it is counted once.

    A handshake that fails or times out ends the connection and gives its place back. One
    listener serves every host the port is bound on, so the cap is process-wide.
    """

    def __init__(
        self,
        handler: MsaHandler,
        tls_context: ssl.SSLContext,
        *,
        hostname: str | None = None,
        handshake_timeout: float | None = None,
        max_handshakes: int | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """``hostname`` is the name the greeting and EHLO carry (see :func:`_smtp`);
        ``handshake_timeout`` and ``max_handshakes`` default to
        :data:`~.limits.TLS_HANDSHAKE_TIMEOUT` and :data:`~.limits.MAX_TLS_HANDSHAKES`;
        ``clock`` times the refusal log lines."""
        self.guard = handler.guard
        self._clock = clock
        self.tls_context = tls_context
        self.new_smtp = implicit_tls_smtp_factory(handler, hostname=hostname)
        self.handshake_timeout = (
            TLS_HANDSHAKE_TIMEOUT if handshake_timeout is None else handshake_timeout
        )
        self.max_handshakes = MAX_TLS_HANDSHAKES if max_handshakes is None else max_handshakes
        #: Connections let in and not yet through their handshake: what the cap counts.
        self.handshaking = 0
        self._tasks: set[asyncio.Task[None]] = set()
        self._noted: float | None = None
        self._suppressed = 0

    def __call__(self) -> asyncio.Protocol:
        return _RawConnection(self)

    def track(self, task: asyncio.Task[None]) -> None:
        """Hold a reference to a handshake task until it is over (the loop keeps only weak ones)."""
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def note_refused(self) -> None:
        """One INFO line per :data:`~.limits.LOG_INTERVAL` for connections closed because too many
        handshakes were in progress (the rest are counted into the next line)."""
        now = self._clock()
        if self._noted is not None and now - self._noted < LOG_INTERVAL:
            self._suppressed += 1
            return
        suppressed, self._suppressed, self._noted = self._suppressed, 0, now
        log.info(
            "SMTP limit: refused a connection to the implicit-TLS port, %d TLS handshakes are "
            "already in progress%s",
            self.max_handshakes,
            f" ({suppressed} similar refusals suppressed)" if suppressed else "",
        )


class _RawConnection(asyncio.Protocol):
    """One client of :class:`ImplicitTLSListener`, from accept until its SMTP object takes over.

    It is the protocol of the plain TCP transport and, because ``loop.start_tls`` keeps the
    protocol it is given, of the TLS layer through the handshake. The SMTP object is made only
    when the handshake is done, with ``connection_made`` called on the TLS transport. ``start_tls``
    treats its protocol as made from the start, so the TLS layer can hand over data, or the peer's
    close, in the same event-loop turn that ends the handshake, before the SMTP object could have
    been made (aiosmtpd asserts a session in ``eof_received``): this object keeps them and replays
    them to the SMTP object, in order, once it has.
    """

    def __init__(self, listener: ImplicitTLSListener) -> None:
        self._listener = listener
        #: What the guard admitted, until the SMTP object takes it over or it is released.
        self._admitted: Connection | None = None
        self._early: list[bytes] = []
        self._early_eof = False
        self._lost = False

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        assert isinstance(transport, asyncio.Transport)  # the socket transport create_server makes
        listener = self._listener
        # Nothing is read until start_tls has put the TLS layer in front of this protocol.
        transport.pause_reading()
        if listener.guard is not None:
            self._admitted, refusal = admit_transport(listener.guard, transport)
            if refusal is not None:
                transport.abort()
                return
        if listener.handshaking >= listener.max_handshakes:
            self._release()
            listener.note_refused()
            transport.abort()
            return
        listener.handshaking += 1
        listener.track(asyncio.get_running_loop().create_task(self._handshake(transport)))

    def data_received(self, data: bytes) -> None:
        # Only the TLS layer calls this (the raw transport is not read), right after the handshake.
        self._early.append(data)

    def eof_received(self) -> bool | None:
        self._early_eof = True
        return None

    def connection_lost(self, exc: Exception | None) -> None:
        self._lost = True

    async def _handshake(self, transport: asyncio.Transport) -> None:
        """Run the TLS handshake and hand the connection to an SMTP object, or give it up."""
        listener = self._listener
        try:
            tls_transport = await asyncio.get_running_loop().start_tls(
                transport,
                self,
                listener.tls_context,
                server_side=True,
                ssl_handshake_timeout=listener.handshake_timeout,
            )
        except asyncio.CancelledError:
            self._give_up(transport)
            raise
        except Exception as exc:
            self._give_up(transport)
            if isinstance(exc, OSError):  # a handshake that failed, timed out or was cut off
                log.debug(
                    "implicit-TLS handshake from %s failed: %s: %s",
                    transport.get_extra_info("peername"),
                    type(exc).__name__,
                    exc,
                )
            else:
                log.exception("implicit-TLS handshake failed unexpectedly")
            return
        finally:
            listener.handshaking -= 1
        if tls_transport is None or self._lost:  # the connection was closed under the handshake
            self._give_up(transport)
            return
        try:
            self._hand_over(tls_transport)
        except Exception:  # noqa: BLE001 - one bad session must not leave a half-made connection
            log.exception("implicit-TLS session could not be started")
            tls_transport.abort()
            self._release()

    def _hand_over(self, tls_transport: asyncio.Transport) -> None:
        """Make the SMTP object on the TLS transport and give it what arrived meanwhile."""
        smtp = self._listener.new_smtp()
        if self._admitted is not None and isinstance(smtp, GuardedSMTP):
            smtp.adopt(self._admitted)
        smtp.connection_made(tls_transport)
        tls_transport.set_protocol(smtp)
        early, self._early = self._early, []
        for data in early:
            smtp.data_received(data)
        if self._early_eof:
            smtp.eof_received()

    def _give_up(self, transport: asyncio.Transport) -> None:
        """The connection is not going to be served: close it and free its place."""
        transport.abort()
        self._release()

    def _release(self) -> None:
        guard = self._listener.guard
        if guard is not None and self._admitted is not None:
            guard.release(self._admitted)
