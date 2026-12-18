"""Shared aiosmtpd session diagnostics for every SMTP listener's handler.

aiosmtpd's ``SMTP.handle_exception`` logs a full traceback at ERROR for any
unhandled session exception *unless the event handler defines its own*. For a
peer that drops mid-STARTTLS that is pure noise (scanners, probes, clients that
reject our certificate): :class:`SessionExceptionLogging` downgrades exactly
that class of error to one INFO line. Every other exception keeps its full
traceback in the log and is answered with a transient ``451`` (so the sender
retries), whose text names neither the exception's class nor its message
(:data:`INTERNAL_ERROR_REPLY`).

A module of its own (not ``auth.py``, which is about authentication) so
``inbound.py`` and ``msa.py`` share one implementation without importing each
other. It also holds the aiosmtpd ``SMTP`` base classes of the listeners
(:class:`ThreadedAuthSMTP`, :class:`QuietSMTP`), which ``limits.py`` builds on
without importing ``auth.py`` and all that it pulls in. They derive from
:class:`~.datastage.DataStageSMTP`, which reads a message's DATA into one buffer,
so every listener class has that one DATA stage.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import ssl
from collections.abc import Awaitable, Callable
from types import TracebackType
from typing import Any

from aiosmtpd.smtp import SMTP, AuthResult, Envelope, Session, TLSSetupException

from ..eas.auth import run_signin
from .datastage import DataStageSMTP

log = logging.getLogger(__name__)

#: What the greeting says after the host name (``220 <host> ESMTP``) on every listener. aiosmtpd's
#: own text is ``Python SMTP <version>``: the name and release of the SMTP library, to anyone who
#: connects. Not empty, because aiosmtpd takes its own text for an empty one.
SMTP_IDENT = "ESMTP"

#: What an unexpected exception in a session is answered with: ``451`` (RFC 5321: "local error in
#: processing", the command may succeed later) and RFC 3463's 4.3.0, "other or undefined mail
#: system status" (class 4, transient; subject 3, the mail system itself). Transient on purpose:
#: what fails here is this server -- a locked or full database, a full disk, memory -- not the
#: message, and a permanent 5xx makes the sending server bounce mail that a retry minutes later
#: would have delivered. A message that trips a real bug every time is retried until the sender's
#: queue gives up and bounces it then; it is never lost in silence. The reply names no exception
#: class and carries no message: an internal error's text can hold what the peer must not see (a
#: database error holds its SQL and parameters), and it stays in the log.
INTERNAL_ERROR_REPLY = "451 4.3.0 Internal server error, try again later"

_ABORT_CAUSES = (
    ConnectionResetError,
    ssl.SSLError,
    asyncio.IncompleteReadError,
    TimeoutError,
    BrokenPipeError,
)


def _cause_of(error: BaseException) -> BaseException | None:
    """The first aborted-connection style error in ``error``'s cause chain."""
    seen: set[int] = set()
    cur: BaseException | None = error
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if isinstance(cur, _ABORT_CAUSES):
            return cur
        cur = cur.__cause__ or cur.__context__
    return None


def _peer_from_traceback(tb: TracebackType | None) -> object:
    """Best-effort peer: the handler hook receives only the error, so recover the
    ``SMTP`` instance (and its ``session.peer``) from the raising frames."""
    try:
        while tb is not None:
            owner = tb.tb_frame.f_locals.get("self")
            if isinstance(owner, SMTP) and owner.session is not None:
                return owner.session.peer
            tb = tb.tb_next
    except Exception:  # noqa: BLE001 - diagnostics must never raise
        pass
    return None


class SessionExceptionLogging:
    """Mixin giving an aiosmtpd handler a quiet ``handle_exception``: an aborted connection gets
    one INFO line, any other exception its traceback in the log and :data:`INTERNAL_ERROR_REPLY` on
    the wire."""

    async def handle_EHLO(  # noqa: N802 - aiosmtpd hook
        self,
        server: SMTP,
        session: Session,
        envelope: Envelope,
        hostname: str,
        responses: list[str],
    ) -> list[str]:
        # aiosmtpd 1.4.6 adds an AUTH line after STARTTLS even when every mechanism is
        # excluded. Its five-argument hook also owns setting the client's EHLO name.
        session.host_name = hostname
        if "AUTH" not in server._smtp_methods:
            return [line for line in responses if not line.startswith("250-AUTH ")]
        return responses

    async def handle_exception(self, error: Exception) -> str:
        peer: object = None
        try:
            peer = _peer_from_traceback(error.__traceback__)
            cause = _cause_of(error)
            if isinstance(error, TLSSetupException) or cause is not None:
                shown = cause if cause is not None else error.__cause__ or error
                log.info(
                    "%r SMTP session aborted: %s: %s",
                    peer,
                    type(shown).__name__,
                    shown,
                )
                # Only a TLSSetupException is about TLS (and aiosmtpd closes the
                # transport without pushing it). Any other abort is a plain
                # dropped connection, and that reply IS pushed to the client.
                if isinstance(error, TLSSetupException):
                    return "421 4.7.0 TLS handshake failed"
                return "421 4.4.2 Connection aborted"
        except Exception:  # noqa: BLE001 - never raise out of the hook
            pass
        with contextlib.suppress(Exception):
            log.exception("%r SMTP session exception", peer, exc_info=error)
        return INTERNAL_ERROR_REPLY


class ClosedPeerMixin:
    """Mixed into an aiosmtpd ``SMTP``: a reply pushed to a peer that already hung up ends quietly.

    A scanner that sends HTTP to an implicit-TLS port and disconnects leaves aiosmtpd pushing
    ``500 Error: bad syntax`` onto a dead transport, which surfaced as an ``AttributeError``
    from ``asyncio/sslproto.py`` (``_write_appdata`` on a ``None`` transport) and a full
    traceback. Only the closed-transport cases are absorbed (the transport is gone or closing,
    ``ConnectionError``, that ``AttributeError``); any other error still propagates.
    """

    async def push(self, status: Any) -> None:
        transport = getattr(self, "transport", None)
        if transport is None or transport.is_closing():
            log.debug("SMTP reply dropped: peer already disconnected")
            return
        try:
            await super().push(status)  # type: ignore
        except ConnectionError:
            log.debug("SMTP reply dropped: peer disconnected mid-response")
        except AttributeError as exc:
            if "_write_appdata" not in str(exc):
                raise
            log.debug("SMTP reply dropped: TLS transport already gone")
            with contextlib.suppress(Exception):
                transport.close()


async def _answer(result: AuthResult | Awaitable[AuthResult]) -> AuthResult:
    """The answer of an AUTH mechanism of :class:`ThreadedAuthSMTP`: ``result`` itself when aiosmtpd
    refused the client's input before it reached the authenticator (and has replied), else the
    authenticator's call, waited for."""
    return result if isinstance(result, AuthResult) else await result


class ThreadedAuthSMTP(DataStageSMTP):
    """aiosmtpd's ``SMTP`` with the ``authenticator=`` called in a worker thread, and
    with :class:`~.datastage.DataStageSMTP`'s reading of a message's DATA.

    aiosmtpd 1.4.6 calls the authenticator synchronously, from ``auth_PLAIN`` and ``auth_LOGIN``,
    and takes whatever it returns for the answer (a coroutine would count as a success). A password
    check (argon2: about 0.1 s, after a database wait) therefore held every other connection of the
    process while it ran. Both mechanisms reach the authenticator through ``_authenticate``: here
    that returns the call as a coroutine, and both mechanisms wait for it, so their parsing,
    challenges and replies stay aiosmtpd's own. The authenticator is unchanged; it runs in a thread,
    so it must not use the event loop.

    Several threads at once would be several checks started before the first failure was counted,
    so an authenticator that has a ``turn(session, auth_data)`` (:class:`~.auth.SmtpAuthenticator`
    has) gets its turn first, in the event loop, and keeps it until its call has ended, whether or
    not the client is still there.
    """

    def _authenticate(self, mechanism: str, auth_data: Any) -> Any:
        return self._check_in_turn(super()._authenticate, mechanism, auth_data)

    async def _check_in_turn(
        self, check: Callable[[str, Any], AuthResult], mechanism: str, auth_data: Any
    ) -> AuthResult:
        """``check`` in a worker thread, once it is this client's turn."""
        turn = getattr(self._authenticator, "turn", None)
        async with contextlib.nullcontext() if turn is None else turn(self.session, auth_data):
            work = asyncio.ensure_future(run_signin(check, mechanism, auth_data, shed=False))
            try:
                return await asyncio.shield(work)
            finally:
                # A client that hangs up cancels this coroutine (aiosmtpd cancels the session, on
                # the end of the stream and again on the lost connection), not the thread that is
                # checking its password, which counts its failure when it ends. The turn is kept
                # until then, or the next check could start before that failure is recorded.
                while not work.done():
                    with contextlib.suppress(asyncio.CancelledError):
                        await asyncio.wait({work})

    async def auth_PLAIN(self, _: Any, args: list[str]) -> AuthResult:  # noqa: N802 - aiosmtpd name
        return await _answer(await super().auth_PLAIN(_, args))

    async def auth_LOGIN(self, _: Any, args: list[str]) -> AuthResult:  # noqa: N802 - aiosmtpd name
        return await _answer(await super().auth_LOGIN(_, args))


class QuietSMTP(ClosedPeerMixin, ThreadedAuthSMTP):
    """:class:`ThreadedAuthSMTP` that tolerates a peer hanging up mid-response."""


class _ImplicitTLSMarker:
    """Truthy stand-in for aiosmtpd's ``_tls_protocol`` on a socket that was TLS from byte one."""


class ImplicitTLSMixin:
    """Mixed into an aiosmtpd ``SMTP`` on a socket that is TLS from the first byte (the 465 role:
    ``loop.create_server(ssl=...)``, or a ``loop.start_tls`` upgrade right after accept).

    aiosmtpd decides "is this session encrypted" from ``_tls_protocol``, which only its own
    STARTTLS sets, so on an implicit-TLS socket it believes the session is cleartext: with
    ``auth_require_tls=True`` EHLO would never advertise AUTH, and with ``False`` it warns about
    an insecure setup on every construction. We keep ``auth_require_tls=True`` and tell aiosmtpd
    the truth in ``connection_made``, but ONLY when the transport really carries TLS (it reports
    an ``sslcontext``). A cleartext transport leaves ``_tls_protocol`` unset, so AUTH stays
    refused 538 there.
    """

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        super().connection_made(transport)  # type: ignore
        if transport.get_extra_info("sslcontext") is not None:
            self._tls_protocol = _ImplicitTLSMarker()
