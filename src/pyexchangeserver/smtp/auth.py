"""SMTP AUTH + authenticated-submission primitives shared by every listener that
accepts authenticated mail: the dedicated MSA ports (587/465, :mod:`.msa`) and
the optional-AUTH port-25 listener (:class:`~pyexchangeserver.smtp.inbound.InboundHandler`).

Kept in a module of its own — rather than on ``MsaHandler`` — so the MX handler
can reuse the one implementation without importing the MSA handler class (and
so neither listener's handler depends on the other). Three pieces:

* :class:`SmtpAuthenticator` — the aiosmtpd ``authenticator=`` callable: validates
  ``AUTH PLAIN``/``LOGIN`` against the argon2 store (RFC 4954) behind one
  verified-credential :class:`~pyexchangeserver.eas.auth.AuthCache`.
* :func:`sender_authorized` — the envelope reverse-path ownership gate
  (RFC 6409 §6.1).
* :func:`submit_as` — hand an authenticated message to the durable
  :func:`~pyexchangeserver.smtp.submission.submit` pipeline, prepared before its write
  transaction.

Anything reaching :func:`submit_as` MUST have come from a session the
authenticator accepted; the callers derive ``identity`` solely from
``session.auth_data``, which only a successful authenticator sets.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import threading
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import AbstractAsyncContextManager, suppress

from aiosmtpd.smtp import SMTP, AuthResult, Envelope, LoginPassword
from aiosmtpd.smtp import Session as SmtpSession
from sqlalchemy.orm import Session, sessionmaker

from ..authlimit import AuthRateLimiter
from ..content.headerguard import HeaderLimits, MessageLimitError, limit_reply
from ..content.reading import MessageReading
from ..eas.auth import AuthCache, AuthError, authenticate_login
from ..pendingsend import compose_after_commit, compose_pending_sends_steps
from ..sendidentity import (
    CallerIdentity,
    aligned_envelope_sender,
    gate_send_identity,
    read_caller_identity,
)
from ..slotsteps import Steps, need_slot, run_blocking
from ..store import Mailbox, User, session_scope, user_by_address
from ..store.models import AppPassword, WebTotp
from . import submission
from .sendkey import AlreadySentError, fingerprint_of
from .submission import (
    LargeMessageSlot,
    PreparedSubmission,
    commit_submission,
    prepare_submission,
)

log = logging.getLogger(__name__)


class Handoff:
    """A message passed to a worker thread so that nobody up the stack keeps it: the worker
    takes it, once, and what it holds is the only reference there is.

    aiosmtpd's envelope, the handler's coroutine and the arguments of ``asyncio.to_thread`` each
    held the one message for as long as its delivery or submission ran (past the reply, until the
    envelope was collected). A delivery makes the message it stores once, at the end, from the
    header block it has changed and the original's body; the original goes then, if nothing else
    holds it, and that is one message of a megabyte or more that is not alive while the reading of
    the stored one is (:func:`~pyexchangeserver.delivery.prepare_delivery`). A submission
    (:func:`submit_as`) lets go of its message once it has committed, and with no other reference
    that frees it, in its slot.
    """

    __slots__ = ("_message", "reading")

    def __init__(self, message: bytes, reading: MessageReading | None = None) -> None:
        self._message: bytes | None = message
        #: The one reading of the message, made with its header check at the end of DATA
        #: (:func:`read_and_check`), for the worker that prepares the message to take every
        #: copy of it from. The worker takes it as it takes the message
        #: (:meth:`take_reading`), so that nothing but the worker holds it.
        self.reading: MessageReading | None = reading

    def take(self) -> bytes:
        message, self._message = self._message, None
        if message is None:
            raise ValueError("the message has been taken")
        return message

    def take_reading(self) -> MessageReading | None:
        """The reading made at the end of DATA, if there is one; this no longer holds it."""
        reading, self.reading = self.reading, None
        return reading


#: Reply while the peer IP is rate-limited. 454 4.7.0 "Temporary authentication
#: failure" (RFC 4954 §6): transient, so a legitimate client retries later
#: instead of treating it as a permanent 535. Identical whatever the
#: credentials, so it is no oracle for account existence or password.
AUTH_BLOCKED_REPLY = "454 4.7.0 Temporary authentication failure"


def _peer_ip(peer: object) -> str | None:
    """The client address in a session's ``peer`` (a ``(host, port, ...)`` tuple), or ``None``."""
    return peer[0] if isinstance(peer, tuple) and peer and isinstance(peer[0], str) else None


def log_accepted(
    session: SmtpSession,
    envelope: Envelope,
    content: bytes | None,
    kind: str,
    *,
    size: int | None = None,
) -> None:
    """One INFO line per accepted message. Metadata only: peer, envelope sender,
    recipient count, size — never the subject or body.

    ``size`` is the message's length when the caller no longer holds the message
    (:meth:`~pyexchangeserver.smtp.inbound.InboundHandler.handle_DATA` hands it to its worker and
    lets go of it, so that a delivery holds one copy of it and not two); ``content`` is then
    ``None``."""
    if size is None:
        assert content is not None
        size = len(content)
    log.info(
        "%r message accepted (%s): from=%r rcpts=%d size=%d",
        getattr(session, "peer", None),
        kind,
        envelope.mail_from,
        len(envelope.rcpt_tos),
        size,
    )


async def refuse_oversize_headers(
    session: SmtpSession, envelope: Envelope, content: bytes, limits: HeaderLimits, kind: str
) -> str | None:
    """The DATA reply that refuses ``content`` when it is over ``limits``, else None.

    ``552 5.3.4 Header size exceeds fixed maximum size`` at the end of DATA ([MS-OXSMTP]
    HeaderSizeExceeded, RFC 3463 5.3.4). Checked FIRST, before anything parses or stamps the
    message, so no later step ever meets a header block bigger than Exchange allows. One INFO line,
    metadata only (peer, envelope sender, recipient count, sizes) -- never header content.
    """
    try:
        # (off the event loop: the check reads a message with parts through the MIME parser)
        await asyncio.to_thread(limits.check, content)
    except MessageLimitError as exc:
        log.info(
            "%r message refused (%s): from=%r rcpts=%d size=%d: %s",
            getattr(session, "peer", None),
            kind,
            envelope.mail_from,
            len(envelope.rcpt_tos),
            len(content),
            exc,
        )
        return limit_reply(exc)
    return None


#: The threads the readings of large messages run on, one for each slot (:func:`_reader_threads`).
#: Not workers of the default executor, which the transports and the deliveries share: a reading
#: that holds a slot and waits for a worker, while every worker waits for a slot, would be a
#: deadlock that only the patience (:data:`~.submission.LARGE_SEND_WAIT`) ends. A reading here
#: waits for nothing but the one before it, which holds a slot and is running.
_readers: ThreadPoolExecutor | None = None
_readers_made = threading.Lock()


def _reader_threads() -> ThreadPoolExecutor:
    """The pool of reading threads, made when the first large message needs it."""
    global _readers
    with _readers_made:
        if _readers is None:
            _readers = ThreadPoolExecutor(
                max_workers=submission.MAX_LARGE_SENDS, thread_name_prefix="data-reading"
            )
        return _readers


async def _read_message(content: bytes, limits: HeaderLimits) -> MessageReading:
    """The reading of ``content`` (:meth:`MessageReading.of`, with ``limits``: its check raises
    :class:`MessageLimitError`), made off the event loop.

    A message of :data:`~.submission.LARGE_SEND_BYTES` or more holds a large-message slot while it
    is read, so that at most :data:`~.submission.MAX_LARGE_SENDS` whole-message parses run at once
    a message that is one large text part costs the parser 13.9 x its
    size, and the reading made here, for port 25 (anyone on the internet) and the MSA, ran with no
    bound but the six workers of the default executor; before this check
    the whole parse ran in the delivery's slot. The wait for the slot is made on the event loop
    (:meth:`~.submission.LargeMessageSlot.take_on_the_loop`), so the handler holds no thread while
    it waits, and a wait longer than the patience goes ahead without a slot, as every send does
    (delayed, never refused or lost). The reading runs on a thread of its own pool
    (:func:`_reader_threads`), and the slot is given back when that thread has finished, whatever
    became of the handler (a cancelled handler cannot stop a parse in memory), before the caller
    goes on to rspamd and the sender's DNS: the delivery takes a slot of its own, as it did.

    A smaller message is read by the default executor, as it was, and never waits.
    """
    size = len(content)
    if size < submission.LARGE_SEND_BYTES:
        return await asyncio.to_thread(MessageReading.of, content, limits=limits)
    slot = LargeMessageSlot()
    job: Future[MessageReading] | None = None
    try:
        await slot.take_on_the_loop(size)
        job = _reader_threads().submit(MessageReading.of, content, limits=limits)
        # (the slot goes back when the job is done, or was cancelled before it started: the
        # callback is added before the loop is told, so it has gone back when the handler goes on)
        job.add_done_callback(lambda _done: slot.release())
        return await asyncio.wrap_future(job)
    finally:
        if job is None:
            slot.release()  # (cancelled while it waited, or the pool would not take it)


async def read_and_check(
    session: SmtpSession, envelope: Envelope, content: bytes, limits: HeaderLimits, kind: str
) -> tuple[str | None, MessageReading | None]:
    """:func:`refuse_oversize_headers`, and the one reading of the message that makes it:
    ``(the DATA reply that refuses ``content``, None)`` when it is over
    ``limits``, else ``(None, its reading)``.

    The check was a parse of the message of its own; it is made now as the message is read, and the
    reading it makes is what the delivery or the submission that follows takes every step and every
    copy from (:class:`Handoff`). The refusal, its reply and its log line are those of
    :func:`refuse_oversize_headers`, sizes only.

    A large message is read inside a large-message slot (:func:`_read_message`), which
    is back when this returns.
    """
    try:
        # (off the event loop: the read walks a message with parts through the MIME parser)
        reading = await _read_message(content, limits)
    except MessageLimitError as exc:
        log.info(
            "%r message refused (%s): from=%r rcpts=%d size=%d: %s",
            getattr(session, "peer", None),
            kind,
            envelope.mail_from,
            len(envelope.rcpt_tos),
            len(content),
            exc,
        )
        return limit_reply(exc), None
    return None, reading


class SmtpAuthenticator:
    """aiosmtpd authenticator: AUTH PLAIN/LOGIN against the shared argon2 store.

    The check only reads (:func:`~pyexchangeserver.eas.auth.authenticate` writes nothing, and the
    limiter and the cache are in memory), so ``factory`` may make read-only sessions
    (:func:`~pyexchangeserver.store.create_read_session_factory`), as for
    :func:`~pyexchangeserver.eas.auth.check_credentials`: a sign-in then never asks for the
    database's one write lock and is not held up by a writer that has it.
    """

    def __init__(
        self,
        factory: sessionmaker[Session],
        *,
        auth_cache: AuthCache | None = None,
        limiter: AuthRateLimiter | None = None,
    ) -> None:
        self._factory = factory
        # Per-source-IP failure limiter shared with the web guard (see authlimit); the
        # default is a private one with the policy defaults.
        self._limiter = limiter if limiter is not None else AuthRateLimiter()
        # Shared with the EAS/EWS paths' pattern: a verified-credential
        # cache so repeat submissions skip the argon2 verification.
        self._cache = auth_cache or AuthCache()

    def turn(
        self, session: SmtpSession | None, auth_data: object
    ) -> AbstractAsyncContextManager[None]:
        """The turn of this client's address for the check :meth:`__call__` makes of ``auth_data``
        (:meth:`~pyexchangeserver.authlimit.AuthRateLimiter.turn`), when it is going to make one.

        The listeners' SMTP classes (:class:`~.diagnostics.ThreadedAuthSMTP`) hold it around the
        call, so the checks of one address run one at a time, whichever protocol they arrive on,
        and each reads the block after the failure of the one before it was recorded. It is taken
        here, in the event loop, and not inside ``__call__``: that runs in a worker thread, which
        would be held for the whole wait.
        """
        credential = None
        cached = False
        if isinstance(auth_data, LoginPassword):
            try:
                login = auth_data.login.decode("utf-8")
                password = auth_data.password.decode("utf-8")
            except UnicodeDecodeError:
                pass  # refused without a check, see __call__
            else:
                credential = self._limiter.credential(login, password)
                cached = self._cache.holds(login, password)
        ip = _peer_ip(getattr(session, "peer", None))
        return self._limiter.turn(ip, credential, cached=cached)

    def __call__(
        self,
        server: SMTP,
        session: SmtpSession,
        envelope: Envelope,
        mechanism: str,
        auth_data: object,
    ) -> AuthResult:
        """Validate AUTH PLAIN/LOGIN against the shared argon2 store.

        aiosmtpd decodes both PLAIN and LOGIN into a :class:`LoginPassword`; the
        authenticator is protocol-agnostic past that. On success the session's
        ``auth_data`` carries the authenticated user's primary address, which the
        MAIL/DATA hooks re-resolve to enforce the originator gates. Synchronous, as
        aiosmtpd calls it; the listeners' SMTP classes (:class:`~.diagnostics.ThreadedAuthSMTP`)
        call it in a worker thread, so the verification does not hold the event loop.
        """
        # SECURITY: never log the password, the raw LoginPassword, or auth_data
        # (its repr contains the password). Only peer, username and a reason.
        peer = getattr(session, "peer", None)
        ip = _peer_ip(peer)
        # Rate-limit check BEFORE any parsing/argon2 work; a blocked IP is
        # refused uniformly (even with correct credentials) and not logged
        # per attempt.
        if self._limiter.blocked_for(ip) > 0:
            return AuthResult(success=False, handled=False, message=AUTH_BLOCKED_REPLY)
        if not isinstance(auth_data, LoginPassword):
            log.warning("%r SMTP AUTH %s failed: unsupported credential type", peer, mechanism)
            return AuthResult(success=False, handled=False)
        try:
            login = auth_data.login.decode("utf-8")
            password = auth_data.password.decode("utf-8")
        except UnicodeDecodeError:
            log.warning("%r SMTP AUTH %s failed: credentials not valid UTF-8", peer, mechanism)
            self._limiter.record_failure(ip)
            return AuthResult(success=False, handled=False)
        credential = self._limiter.credential(login, password)
        # A repeat of a credential this IP already failed with (a stuck device on a
        # stale password, a printer resending) is refused like any bad login but
        # costs neither an argon2 verification nor a failure count.
        if self._limiter.is_known_bad(ip, credential):
            return AuthResult(success=False, handled=False)
        with session_scope(self._factory) as db:
            try:
                user, password_id = authenticate_login(db, (login, password), self._cache)
            except AuthError as exc:
                log.warning("%r SMTP AUTH %s failed for user %r: %s", peer, mechanism, login, exc)
                self._limiter.record_failure(ip, credential)
                return AuthResult(success=False, handled=False)
            identity = SubmitterIdentity(
                user.primary_address, _password_stamp(user.password_hash), password_id
            )
        self._limiter.record_success(ip, credential)
        log.info("%r SMTP AUTH %s succeeded for %s", peer, mechanism, identity)
        return AuthResult(success=True, auth_data=identity)


def _password_stamp(password_hash: str) -> str:
    """A digest of the stored password hash: what an authenticated connection remembers of the
    password it signed in with (never the hash, never the password)."""
    return hashlib.sha256(password_hash.encode("utf-8")).hexdigest()[:32]


class SubmitterIdentity(str):
    """The authenticated primary address of an SMTP connection, and (``pw_stamp``) a digest of the
    stored password hash it was authenticated against.

    An ordinary ``str`` to everything that takes an identity. A connection authenticates once and
    may stay open for minutes, so every message looks again (:func:`submitter_allowed`): a
    disabled account, a revoked device or a superseded password submits no more.
    An identity without a stamp (a plain ``str``) is
    judged on the account being active alone.
    """

    pw_stamp: str | None
    app_password_id: str | None

    def __new__(
        cls, address: str, pw_stamp: str | None = None, app_password_id: str | None = None
    ) -> SubmitterIdentity:
        self = super().__new__(cls, address)
        self.pw_stamp = pw_stamp
        self.app_password_id = app_password_id
        return self


def submitter_allowed(session: Session, user: User | None, identity: str) -> bool:
    """Recheck the account and the credential used at AUTH before accepting each message."""
    if user is None or not user.is_active:
        return False
    if not isinstance(identity, SubmitterIdentity) or identity.pw_stamp is None:
        return True
    if not hmac.compare_digest(identity.pw_stamp, _password_stamp(user.password_hash)):
        return False
    if identity.app_password_id is None:
        return session.get(WebTotp, user.id) is None
    device = session.get(AppPassword, identity.app_password_id)
    return device is not None and device.user_id == user.id


def authenticated_identity(session: SmtpSession) -> str | None:
    """The authenticated primary address of ``session``, or ``None`` if it has not
    authenticated. ``auth_data`` is only ever set by :class:`SmtpAuthenticator`
    on a successful AUTH, so this is the single "is this a submission?" test."""
    identity = getattr(session, "auth_data", None)
    return identity if isinstance(identity, str) else None


def sender_authorized(factory: sessionmaker[Session], identity: str, mail_from: str) -> bool:
    """True iff ``mail_from`` resolves (primary or alias) to the user ``identity``.

    No write, so ``factory`` may make read-only sessions (see
    :class:`SmtpAuthenticator`)."""
    with session_scope(factory) as db:
        auth_user = user_by_address(db, identity)
        from_user = user_by_address(db, mail_from)
        return (
            submitter_allowed(db, auth_user, identity)
            and auth_user is not None
            and from_user is not None
            and from_user.id == auth_user.id
        )


def _submitter(db: Session, identity: str) -> tuple[User, Mailbox]:
    """The authenticated user ``identity`` and her mailbox, from ``db``."""
    user = user_by_address(db, identity)
    if user is None or user.mailbox is None:
        raise LookupError(f"authenticated user {identity!r} has no mailbox")
    if not submitter_allowed(db, user, identity):
        # Disabled, or the password changed since this connection signed in.
        raise LookupError(f"authenticated user {str(identity)!r} may no longer submit")
    return user, user.mailbox


def _prepare(
    caller: CallerIdentity,
    content: bytes,
    recipients: list[str],
    *,
    read_copy: bool,
    reading: MessageReading | None = None,
) -> PreparedSubmission:
    """Everything of a submission that needs no database: the identity gate, the envelope sender
    and the wire message (:func:`~pyexchangeserver.smtp.submission.prepare_submission`), made with
    the one reading of the message if the caller has it."""
    # The header From is server-owned exactly as on the EAS submit path:
    # absent -> stamped, forged -> rewritten to the authenticated identity.
    wire = gate_send_identity(caller, content)
    # The SMTP envelope RCPT TO is authoritative (recipients=), so Bcc
    # recipients a MUA placed only in RCPT TO are still delivered. A client that got no 250 after
    # DATA sends the message again, and gives no id for it: the send is known by the Message-ID the
    # client wrote, the message as it sent it and the people on its envelope, taken before the
    # stamps of the wire message.
    return prepare_submission(
        wire,
        sender=aligned_envelope_sender(caller, wire),
        recipients=recipients,
        read_wire_copy=read_copy,
        reading=reading,
        fingerprint=fingerprint_of(wire),
    )


def submit_as(
    factory: sessionmaker[Session],
    identity: str,
    content: bytes | Handoff,
    recipients: list[str],
    *,
    read_factory: sessionmaker[Session] | None = None,
) -> None:
    """:func:`submit_as_steps` run to its end in this thread, which waits in itself for the
    large-message slot a large message needs (a caller with no event loop). The SMTP handlers run
    the steps, and wait for the slot on the event loop."""
    run_blocking(submit_as_steps(factory, identity, content, recipients, read_factory=read_factory))


def submit_as_steps(
    factory: sessionmaker[Session],
    identity: str,
    content: bytes | Handoff,
    recipients: list[str],
    *,
    read_factory: sessionmaker[Session] | None = None,
) -> Steps[None]:
    """Queue ``content`` from the authenticated user ``identity`` via the two halves of ``submit``.

    A megabyte of photos takes seconds to gate, parse and read, and a write transaction that did it
    held the database's one write lock for all of them: every other writer gave up at its 5 s
    timeout. So the work is done before the
    transaction opens, in three steps:

    * READ, short: who the submitter is and what the identity gate asks about her
      (:class:`~pyexchangeserver.sendidentity.CallerIdentity`), and whether a copy of the message
      will be stored here (an envelope recipient has a mailbox: only a guess, since the commit
      works out who is local itself and reads the message then if the guess was wrong). Through
      ``read_factory``, the read-only engine, so that it never asks for the write lock; ``None``
      reads through ``factory``, as every other caller does. The session is closed before the
      next step: a read snapshot held through a long parse would stop every checkpoint.
    * PREPARE, no session: the gate, the envelope sender and the wire message.
    * COMMIT, one short write transaction: the submitter is looked up again and her addresses
      read again. If they are not what the message was gated on (an alias came or went, a grant
      was given or taken away) it is gated and prepared again here, which is what every
      submission did before; otherwise the rows are stored.

    The whole of it is inside the large-message slot, from the first transaction to the end: these
    are steps, and the message waits for the slot (``yield from need_slot``) before the first of
    them, on the event loop with no worker held, and the slot is the
    submission's until the commit has returned and the rule sends it recorded are composed. Nothing
    waits for a slot inside a transaction.

    A client that got no 250 after DATA sends the message again, and gives no id for it: the
    submission is known by the Message-ID the client wrote, by the message and by the people on its
    envelope (:mod:`~pyexchangeserver.smtp.sendkey`). The retry is
    answered 250 as the first was, and the commit, which looks for the send under the write lock,
    stores nothing: no wire message, no local delivery, no rule send.
    """
    message = content.take() if isinstance(content, Handoff) else content
    reading = content.take_reading() if isinstance(content, Handoff) else None
    del content  # (a Handoff's message is held by `message` alone from here)
    reader = read_factory if read_factory is not None else factory
    yield from need_slot(len(message))
    with session_scope(reader) as db:
        user, _ = _submitter(db, identity)
        caller = read_caller_identity(db, user)
        local_copy = any(user_by_address(db, address) is not None for address in recipients)
    prepared = _prepare(caller, message, recipients, read_copy=local_copy, reading=reading)

    with session_scope(factory) as db:
        compose_after_commit(db)  # (an OOF reply a local recipient's delivery decides on)
        user, mailbox = _submitter(db, identity)
        now = read_caller_identity(db, user)
        if now != caller:
            # The one case in which the heavy work still runs inside the transaction: worth a
            # line. (The reading of the wire copy, if one is stored, is made by the commit.)
            log.info(
                "SMTP submission is prepared again inside its transaction: "
                "the caller's addresses changed since they were read"
            )
            prepared = _prepare(now, message, recipients, read_copy=False, reading=reading)
        # The client's message and its reading are read by nobody from here: what is stored is the
        # wire message made of them. Where that is another message (a Bcc header stripped) the
        # client's stood beside it through the INSERT of the copies, a message of megabytes more at
        # the statement where SQLite holds the text of a large body twice; where it is the very same
        # bytes nothing is freed.
        del message, reading
        # save_to_sent=False: SMTP clients (standard mail apps, scan-to-email devices)
        # keep their own copy; the server writes no Sent item. A client that sends again a
        # message it got no 250 for is answered 250, and nothing is stored.
        with suppress(AlreadySentError):
            commit_submission(db, mailbox, prepared, save_to_sent=False)
    # Committed. What was prepared (the wire message and the reading of it) is read by nobody
    # any more, and is let go of here, in the slot and before the composing below, and not
    # when this function returns, after the slot is given back.
    # A rule's forward that the local delivery to a recipient fired was only recorded in it
    # composed here, still inside the slot.
    del prepared
    yield from compose_pending_sends_steps(factory, db, reader=reader)
