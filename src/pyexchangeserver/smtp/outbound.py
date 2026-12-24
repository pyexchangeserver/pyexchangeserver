"""Outbound relay of queued messages.

Drains the :class:`OutboundMessage` queue, DKIM-signs (if configured), and relays
each message. The sender is pluggable — :func:`smarthost_sender` relays through
an authenticated smarthost (e.g. SES) via aiosmtplib, :func:`direct_mx_sender`
resolves each recipient's MX and delivers straight to it, and tests inject a
recording stub. A :data:`Sender` returns a :class:`RecipientOutcome` per
recipient (accepted / transient / permanent) rather than raising for a
message-wide verdict, so delivery status is tracked PER RECIPIENT: a
multi-recipient send retries only the still-pending recipients, is marked SENT
only once none remain pending, and bounces ([RFC 3464] NDR, see :mod:`.dsn`)
only the permanently-failed recipients into the sender's Inbox — never
re-delivering to, or falsely bouncing, an already-accepted recipient. A
Sender MAY still raise for a whole-connection failure it cannot express
per-recipient; the relay classifies the exception
(:func:`_classify_exception`) and applies one disposition to every recipient,
preserving the previous all-or-nothing behavior as a fallback path.

The relay holds one message at a time, and a large one (:data:`STREAM_BYTES` or more) only in
pieces, when its sender and signer are the product's own: the stored
message is read with SQLite's incremental blob I/O, signed from its header block and a body hash
over the pieces, and written as DATA by a chunked writer that makes aiosmtplib's bytes
(:mod:`.outstream`). A message under that size, and one a test's own ``bytes -> bytes`` signer or
``(from, rcpts, bytes)`` sender takes, is read whole and handed over as bytes, as it always was.
The final settle of a row sets its stored copy to nothing: the row stays, for the ClientId retry
answer, and the relay read what a bounce needs of the message before it let go.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import enum
import json
import logging
import re
import sqlite3
import ssl
import time
import weakref
from collections import defaultdict
from collections.abc import Awaitable, Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from email.utils import getaddresses

import aiosmtplib
from sqlalchemy import Engine, event, inspect, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, SessionTransaction, sessionmaker

from ..config import Config
from ..delivery import prepare_delivery, store_delivery
from ..eas.notify import Key, NotificationBus
from ..mailaddr import domain_a_label, fold_address, wire_address
from ..store import Mailbox, OutboundMessage, OutboundState, SpecialFolder, session_scope
from ..store.garbage import Reclaimer, add_garbage_waker
from ..store.service import folder_by_role
from .dsn import build_dsn
from .mx import MxResolutionError, resolve_mx
from .outstream import (
    BLANK_LINE,
    BlobSource,
    SimpleBodyHash,
    StoredSource,
    StreamedMessage,
    WireStream,
    mail_options_for,
    send_streamed,
    signing_view,
    utf8_headers,
)
from .srs import is_srs

logger = logging.getLogger(__name__)


class Disposition(enum.Enum):
    """The verdict a Sender reports for one recipient of one relay attempt."""

    ACCEPTED = "accepted"  # 2xx — delivered to the receiving MX; terminal, never retried/bounced
    TRANSIENT = "transient"  # 4xx / session trouble — stays pending, retried later
    PERMANENT = "permanent"  # 5xx — refused for good; terminal, bounced exactly once


@dataclass(slots=True)
class SessionInfo:
    """What a Sender can tell the relay about the connection an outcome came from (for the
    ``outbound:`` log line only; it never affects delivery). Every field is optional: a stub
    Sender, or a connection that failed early, leaves them None."""

    host: str | None = None  # the MX / smarthost name tried
    ip: str | None = None  # the peer address actually connected
    tls: str | None = None  # negotiated version ("TLSv1.3"); None = the session was in clear
    reply_code: int | None = None  # the final reply to DATA (success path)
    reply_text: str | None = None
    ms: int | None = None  # time spent on the connection


def _storable(text: str) -> str:
    """``text`` with every byte of it that was not UTF-8 as the replacement character. aiosmtplib
    hands such a byte of a reply on as a lone surrogate, which neither SQLite nor a report takes."""
    try:
        raw = text.encode("utf-8", "surrogateescape")
    except UnicodeEncodeError:  # a surrogate that stands for no byte
        raw = text.encode("utf-8", "replace")
    return raw.decode("utf-8", "replace")


@dataclass(frozen=True, slots=True)
class RecipientOutcome:
    disposition: Disposition
    code: int | None = None
    #: What the other server (or the relay) said, always as text that can be stored: a refusal in
    #: Latin-1 could not be, so its row was never settled and no mail behind it left the queue.
    diagnostic: str | None = None
    #: Log-only provenance; excluded from equality so it never changes what an outcome means.
    session: SessionInfo | None = field(default=None, compare=False, repr=False)

    def __post_init__(self) -> None:
        if self.diagnostic is not None and not self.diagnostic.isascii():
            object.__setattr__(self, "diagnostic", _storable(self.diagnostic))


def _mx_domain(recipient: str) -> str:
    """The domain MX is looked up for: lower case, an internationalised name as its A-label."""
    domain = recipient.rsplit("@", 1)[-1].lower()
    if domain.isascii():
        return domain
    try:
        return domain_a_label(domain)
    except ValueError:
        return domain  # (the lookup refuses it)


def _header_end(mime: bytes) -> int:
    """Where the header block of ``mime`` ends (its blank line), or its length."""
    blank = BLANK_LINE.search(mime)
    return len(mime) if blank is None else blank.start()


async def _smtp_send(
    mime: bytes | StreamedMessage,
    *,
    sender: str,
    recipients: list[str],
    info: SessionInfo,
    hostname: str,
    port: int,
    local_hostname: str | None,
    start_tls: bool | None,
    username: str | None = None,
    password: str | None = None,
    tls_context: ssl.SSLContext | None = None,
    validate_certs: bool = True,
    timeout: float | None = 60.0,
    source_address: tuple[str, int] | None = None,
) -> tuple[dict[str, aiosmtplib.SMTPResponse], str]:
    """``aiosmtplib.send`` for one raw message, noting in ``info`` the peer address, the TLS
    version and the final reply (``send`` keeps its client private, so it cannot tell us).

    A :class:`~.outstream.StreamedMessage` is written in pieces by
    :func:`~.outstream.send_streamed`, which is ``sendmail`` with DATA written a piece at a time;
    ``bytes`` go by ``sendmail`` itself."""
    started = time.monotonic()
    client = aiosmtplib.SMTP(
        hostname=hostname,
        port=port,
        local_hostname=local_hostname,
        source_address=source_address,
        timeout=timeout,
        start_tls=start_tls,
        validate_certs=validate_certs,
        tls_context=tls_context,
        username=username,
        password=password,
    )
    try:
        async with client:
            try:
                peer = client.get_transport_info("peername")
                if isinstance(peer, tuple | list) and peer:
                    info.ip = str(peer[0])
                ssl_object = client.get_transport_info("ssl_object")
                info.tls = ssl_object.version() if ssl_object is not None else None
            except Exception:  # noqa: BLE001 - provenance for a log line, never a reason to fail
                logger.debug("outbound: transport info unavailable", exc_info=True)
            # (the envelope goes out with each domain as its A-label, valid with and without
            # SMTPUTF8; the answers are given back under the recipients as they were handed in)
            wire_sender = wire_address(sender)
            wire = {wire_address(r): r for r in recipients}
            wire_rcpts = list(wire)
            try:
                errors, message = await _transaction(client, mime, wire_sender, wire_rcpts)
            except aiosmtplib.SMTPRecipientsRefused as exc:
                for refused in exc.recipients:
                    refused.recipient = wire.get(refused.recipient, refused.recipient)
                raise
            errors = await _further_rounds(client, mime, wire_sender, errors)
            errors = {wire.get(r, r): response for r, response in errors.items()}
    finally:
        info.ms = int((time.monotonic() - started) * 1000)
    info.reply_code, info.reply_text = 250, message
    return errors, message


#: [RFC 5321] §4.5.3.1.10: a server may answer 452 to the RCPTs past the number it takes in one
#: transaction, and the client is then to send the message again, in a new transaction, to those
#: recipients. Microsoft 365 does it after the first RCPT of some tenants' connections.
TOO_MANY_RECIPIENTS = 452
#: Upper bound on the extra transactions a connection carries after the first: Exchange Online
#: takes at most 500 recipients in a message, so even a server that accepts one RCPT in a
#: transaction gets all of one message's recipients in one attempt. The rounds also end when one
#: makes no progress, so this only bounds a server that keeps taking one.
MAX_EXTRA_ROUNDS = 500
#: Upper bound on the time the extra transactions of a connection may take together, for a large
#: message sent a recipient at a time over a slow link: what is left after that is retried by the
#: queue, as every transient answer is. Each command still has its own timeout.
EXTRA_ROUNDS_BUDGET = 600.0

_ENHANCED_STATUS = re.compile(r"^\s*(\d\.\d{1,3}\.\d{1,3})\b")


def _too_many_recipients(response: aiosmtplib.SMTPResponse) -> bool:
    """Whether a RCPT answer says "not in this transaction": 452, with 4.5.3 as its enhanced code
    or none. A 452 with another enhanced code (4.2.2 mailbox full, 4.3.1 no storage) is about the
    recipient or the host, which a new transaction does not change."""
    if response.code != TOO_MANY_RECIPIENTS:
        return False
    found = _ENHANCED_STATUS.match(response.message)
    return found is None or found.group(1) == "4.5.3"


async def _transaction(
    client: aiosmtplib.SMTP,
    mime: bytes | StreamedMessage,
    wire_sender: str,
    wire_rcpts: list[str],
) -> tuple[dict[str, aiosmtplib.SMTPResponse], str]:
    """One mail transaction (MAIL, RCPT for each, DATA) of ``mime`` on the open ``client``: what
    ``sendmail`` returns, or raises. A StreamedMessage is read afresh from the stored copy."""
    if isinstance(mime, StreamedMessage):
        return await send_streamed(client, wire_sender, wire_rcpts, mime)
    await client._ehlo_or_helo_if_needed()
    options = mail_options_for(
        client,
        wire_sender,
        wire_rcpts,
        header_8bit=utf8_headers(mime[: _header_end(mime)]),
        body_8bit=not mime.isascii(),
    )
    return await client.sendmail(wire_sender, wire_rcpts, mime, mail_options=options)


async def _further_rounds(
    client: aiosmtplib.SMTP,
    mime: bytes | StreamedMessage,
    wire_sender: str,
    errors: dict[str, aiosmtplib.SMTPResponse],
) -> dict[str, aiosmtplib.SMTPResponse]:
    """The refusals of a transaction that delivered, after new transactions on the same connection
    for the recipients it refused with 452 (see :data:`TOO_MANY_RECIPIENTS`).

    A round starts only when the one before delivered to somebody, so the rounds end: at the latest
    when nobody is left, and earlier when a round makes no progress (every RCPT refused), when the
    server closes the connection or fails the transaction, or when :data:`MAX_EXTRA_ROUNDS` or
    :data:`EXTRA_ROUNDS_BUDGET` is used up. What is left is what the first transaction would have
    returned for it: the 452 answer, a transient outcome for the queue to retry. This never raises
    (apart from a cancellation): whoever was accepted was delivered, and an exception here would
    make the caller forget that and send to them again.
    """
    started = time.monotonic()
    rounds = 0
    while rounds < MAX_EXTRA_ROUNDS and time.monotonic() - started < EXTRA_ROUNDS_BUDGET:
        again = [r for r, response in errors.items() if _too_many_recipients(response)]
        if not again:
            break
        rounds += 1
        try:
            round_errors, _ = await _transaction(client, mime, wire_sender, again)
        except aiosmtplib.SMTPRecipientsRefused:
            break  # nobody was accepted: no progress
        except Exception as exc:  # noqa: BLE001 - the earlier rounds delivered; see the docstring
            logger.info(
                "outbound: round %d for %d recipients refused with 452 ended (%s)",
                rounds + 1,
                len(again),
                type(exc).__name__,
            )
            break
        errors = {r: e for r, e in errors.items() if r not in again} | round_errors
    return errors


# (envelope_from, recipients, mime_bytes) -> {recipient: RecipientOutcome for EVERY input
# recipient}. A Sender SHOULD return an outcome for every recipient it was handed. It MAY still
# raise for a whole-connection failure it cannot express per-recipient; the relay then classifies
# the exception and applies one disposition to all recipients (see _classify_exception). A Sender
# MAY also return None instead of a dict — the pre-per-recipient (void) shape, treated as ACCEPTED
# for every recipient it was handed (no raise meant full success under the old contract) — kept so
# a Sender written to the old contract still behaves correctly under the new one. The mime is always
# ``bytes`` for a plain function; only a StreamingSender is ever handed a StreamedMessage instead.
Sender = Callable[[str, list[str], bytes], Awaitable[dict[str, RecipientOutcome] | None]]


#: A message of this many bytes or more goes through the relay in pieces, when its sender and its
#: signer can take it: the size at which a send takes a large-send slot
#: (``submission.LARGE_SEND_BYTES``, which imports this module, so it cannot be imported here; a
#: test holds the two together).
STREAM_BYTES = 1024 * 1024


class StreamingSender:
    """A :data:`Sender` that also takes a :class:`~.outstream.StreamedMessage` in place of the
    ``bytes``: what :func:`smarthost_sender` and :func:`direct_mx_sender` return, so that the relay
    can hand them a large message in pieces. Called with ``bytes`` it is the function it wraps.

    The relay streams only to one of these (``isinstance``): any other Sender, a test's own
    function above all, is handed the whole message as ``bytes`` whatever its size.
    """

    def __init__(
        self,
        send: Callable[
            [str, list[str], bytes | StreamedMessage],
            Awaitable[dict[str, RecipientOutcome] | None],
        ],
    ) -> None:
        self._send = send

    async def __call__(
        self, envelope_from: str, recipients: list[str], mime: bytes | StreamedMessage
    ) -> dict[str, RecipientOutcome] | None:
        return await self._send(envelope_from, recipients, mime)


#: A line break (or NUL) in an envelope address would end its RCPT TO / MAIL FROM command and start
#: another; aiosmtplib does not check addresses for them.
_ENVELOPE_BREAKS = re.compile(r"[\r\n\x00]")


def unsafe_envelope_address(address: str) -> bool:
    """Whether ``address`` could not travel in one SMTP command (it holds CR, LF or NUL)."""
    return _ENVELOPE_BREAKS.search(address) is not None


def mailbox_key(address: str) -> str:
    """What names the mailbox of ``address``: two spellings of one mailbox have one key. An
    internationalised domain is one mailbox in its U-label and its A-label spelling."""
    return address.casefold() if address.isascii() else fold_address(address)


def unique_addresses(addresses: Iterable[str]) -> list[str]:
    """``addresses`` with the case-duplicates collapsed, the first spelling and the order kept.

    ``Bob@Example.com`` and ``bob@example.com`` are one mailbox for every practical purpose (the
    domain is case-insensitive by RFC 5321 and the local part is, in practice, everywhere): a
    recipient listed twice under two spellings was relayed twice and got the message twice.
    """
    seen: dict[str, str] = {}
    for address in addresses:
        seen.setdefault(mailbox_key(address), address)
    return list(seen.values())


DkimSigner = Callable[[bytes], bytes]


class _RecipientState(enum.StrEnum):
    PENDING = "pending"
    SENT = "sent"
    FAILED = "failed"


@dataclass(slots=True)
class _RecipientStatus:
    state: _RecipientState
    code: int | None = None
    diag: str | None = None


def _parse_recipient_status(raw: str | None, recipients: list[str]) -> dict[str, _RecipientStatus]:
    """Parse the stored JSON map; any recipient absent from it (incl. raw=None, a legacy/
    freshly-queued row) starts PENDING. Keyed exactly by the envelope_to strings."""
    stored = json.loads(raw) if raw else {}
    result: dict[str, _RecipientStatus] = {}
    for r in recipients:
        entry = stored.get(r)
        if entry is None:
            result[r] = _RecipientStatus(_RecipientState.PENDING)
        else:
            result[r] = _RecipientStatus(
                _RecipientState(entry["state"]), entry.get("code"), entry.get("diag")
            )
    return result


def _dump_recipient_status(status: dict[str, _RecipientStatus]) -> str:
    return json.dumps(
        {r: {"state": s.state.value, "code": s.code, "diag": s.diag} for r, s in status.items()}
    )


@dataclass(slots=True)
class _DueMessage:
    id: int
    sender: str
    pending: list[str]
    attempts: int = 0  # attempts already made (the log line says attempt=attempts+1)
    #: The sender's mailbox; ``None`` for a message relayed for a third party (an SRS bounce).
    mailbox_id: int | None = None
    #: The stored message's length in bytes (the row's ``mime_len``, or the length of its old column
    #: while the row is still in the previous release's form). The message itself is not read with
    #: the queue: the relay reads each when it reaches it, one at a time.
    size: int = 0

    @property
    def is_relay(self) -> bool:
        """Whether this is a bounce passed on for a third party rather than a message of ours: no
        mailbox, and the null sender. ``smtp/inbound.py``'s SRS relay is the only producer of a row
        with no mailbox, and it always queues the null sender."""
        return self.mailbox_id is None and not self.sender

    @property
    def is_third_party(self) -> bool:
        """Whether the bytes are somebody else's, so that our key must not vouch for them: a
        relayed bounce (:attr:`is_relay`), or a rule's redirect of mail from outside (the original
        message under an SRS envelope sender, the only row of ours that has one). The ARC seal of
        the redirect is what speaks for our hop."""
        return self.is_relay or is_srs(self.sender.partition("@")[0])


@dataclass(slots=True)
class _Stored:
    """What the relay read of one message before it sent it: either the whole message (``mime``) or
    a reader of it (``source``) with the head of it. ``original`` is what a report of a failure
    needs of it, read before the final settle lets go of the stored copy: the message itself, or its
    header block through the first blank line (all that :func:`~.dsn.build_dsn` reads)."""

    original: bytes
    mime: bytes | None = None
    source: BlobSource | StoredSource | None = None


@dataclass(slots=True)
class _Owed:
    """A message the sender has answered for, whose attempt is not yet recorded in full: its
    verdicts, and how far recording them got (the settle, then the report of a failure)."""

    message: _DueMessage
    relayed: _Relayed
    elapsed_ms: int
    result: _SettleResult | None = None
    reported: bool = False
    dsn_keys: list[Key] = field(default_factory=list)


@dataclass(slots=True)
class _Relayed:
    """One attempt at a message: the verdicts, what a report may need of it, and the DKIM-Signature
    that went in front of it (``b""`` unsigned, ``None`` when it was not signed: the signer failed,
    or the message was not read)."""

    outcomes: dict[str, RecipientOutcome]
    original: bytes | None
    signature: bytes | None


#: The header fields a DKIM signature covers when the message has them ([RFC 6376] section 5.4:
#: every header field whose change would alter what the message says or how it is read). The
#: author and the addressing (From, Sender, Reply-To, To, Cc, Resent-*), the identity and the
#: threading (Subject, Date, Message-ID, In-Reply-To, References), the list headers, and the MIME
#: headers -- Content-Type carries ``method=`` of an iMIP message, so a relay that changed it would
#: turn an invite into mail. Without these a relay could alter the unsigned ones under a signature
#: that still verifies.
DKIM_SIGNED_HEADERS = frozenset(
    {
        b"from",
        b"sender",
        b"reply-to",
        b"to",
        b"cc",
        b"subject",
        b"date",
        b"message-id",
        b"in-reply-to",
        b"references",
        b"mime-version",
        b"content-type",
        b"content-transfer-encoding",
        b"content-id",
        b"content-description",
        b"resent-date",
        b"resent-from",
        b"resent-sender",
        b"resent-to",
        b"resent-cc",
        b"resent-message-id",
        b"list-id",
        b"list-help",
        b"list-unsubscribe",
        b"list-subscribe",
        b"list-post",
        b"list-owner",
        b"list-archive",
    }
)


def dkim_header_part(mime: bytes) -> bytes:
    """``mime`` up to and including its first blank line, the header block as dkimpy reads it (the
    first empty line once the message is split on ``\\r?\\n``), or ``mime`` whole when it has none.

    dkimpy's ``rfc822_parse`` splits the WHOLE message into lines (a ``bytes`` for each, then the
    body joined again: three and a half times the message in memory) before it reads the first of
    them. The signed header list and the From domains come from the headers alone, which stop at
    the blank line, so they are read from the block: what they find, and what a malformed block
    raises, is the same.
    """
    blank = BLANK_LINE.search(mime)
    return mime if blank is None else mime[: blank.end()]


def dkim_header_list(mime: bytes) -> list[bytes]:
    """The ``h=`` list for ``mime``: each standard header once per instance the message has, in
    message order, and ``from`` once MORE than the message has it.

    The extra ``from`` is the over-signature of [RFC 6376] section 5.4: the signature then also
    covers "there is no second From", so a header added in transit cannot ride a valid signature.
    Only headers that exist are listed (a listed header the message lacks would be over-signed
    too, and any hop that added one -- a Reply-To, say -- would break the signature).

    Only the header block is read (:func:`dkim_header_part`).
    """
    import dkim

    headers, _body = dkim.rfc822_parse(dkim_header_part(mime))
    signed = [name.lower() for name, _value in headers if name.lower() in DKIM_SIGNED_HEADERS]
    return [*signed, b"from"]


def sign_wire_stream(
    stream: WireStream, selector: bytes, domain: bytes, private_key: bytes
) -> bytes:
    """``dkim.sign(message, ..., include_headers=dkim_header_list(message))`` for the message of
    ``stream``, which is read in pieces: the same DKIM-Signature header, byte for byte (the clock
    being the same), made from the header block and a body hash taken over the body as the wire
    carries it.

    This is dkimpy 1.1.8's ``DKIM.sign`` for what the relay asks of it (rsa-sha256 and
    ``c=relaxed/simple``, ``i=@domain``, no ``l=``) with its one step that reads the whole body
    taken out: the fields and their order, the hashing of the headers and the signing are dkimpy's
    own (``DKIM.gen_header``). That is why dkimpy is pinned. The corpus tests of
    ``tests/sending/test_relay_stream.py`` compare this with ``dkim.sign`` over every shape
    of message.

    A message with a lone CR in its body is signed as the wire carries it (the CR a CRLF), which
    ``dkim.sign`` of the stored bytes does not: it kept the CR in the body it hashed while
    aiosmtplib sent a CRLF, so the signature did not verify at the far end (measured; see
    :func:`~.outstream.signing_view`, which the whole-message signer applies too, so that both
    paths sign a message alike).
    """
    import dkim

    signer = dkim.DKIM(stream.header_block)  # the headers dkim.sign finds in the whole message
    try:
        key = dkim.parse_pem_private_key(private_key)
    except dkim.UnparsableKeyError as exc:
        raise dkim.KeyFormatError(str(exc)) from exc
    canonicalization = dkim.CanonicalizationPolicy.from_c_value(b"relaxed/simple")
    include_headers = tuple(name.lower() for name in dkim_header_list(stream.header_block))
    body = SimpleBodyHash()
    for piece in stream.body():
        body.update(piece)
        del piece  # one piece at a time: the next is read when this one has been hashed
    signer.hasher = dkim.HASH_ALGORITHMS[signer.signature_algorithm]
    fields = [
        (b"v", b"1"),
        (b"a", signer.signature_algorithm),
        (b"c", canonicalization.to_c_value()),
        (b"d", domain),
        (b"i", b"@" + domain),
        (b"q", b"dns/txt"),
        (b"s", selector),
        (b"t", str(int(time.time())).encode("ascii")),
        (b"h", b" : ".join(include_headers)),
        (b"bh", base64.b64encode(body.digest())),
        (b"b", b"0" * 60),
    ]
    header = signer.gen_header(fields, include_headers, canonicalization, b"DKIM-Signature", key)
    return b"DKIM-Signature: " + header


class _KeySigner:
    """:func:`make_dkim_signer`'s signer. Called with a message it is the ``bytes -> bytes``
    :data:`DkimSigner` it always was; :meth:`sign_stream` is the same signature made from the pieces
    of a large message (the relay uses it for a :class:`~.outstream.StreamedMessage`)."""

    def __init__(self, domain: str, selector: str, private_key: bytes) -> None:
        self._domain = domain
        self._selector = selector
        self._private_key = private_key

    def __call__(self, mime: bytes) -> bytes:
        import dkim

        # The message goes out as stored; the signature covers it as DATA will carry it (a lone CR
        # in the body is a CRLF there: see signing_view), as the streamed signature does.
        view = signing_view(mime)
        signature = dkim.sign(
            view,
            self._selector.encode(),
            self._domain.encode(),
            self._private_key,
            include_headers=dkim_header_list(view),
        )
        return signature + mime

    def sign_stream(self, stream: WireStream) -> bytes:
        """The DKIM-Signature header to put in front of the message of ``stream``."""
        return sign_wire_stream(
            stream, self._selector.encode(), self._domain.encode(), self._private_key
        )


def make_dkim_signer(domain: str, selector: str, private_key: bytes) -> DkimSigner:
    """Build a DKIM signer that prepends a DKIM-Signature header (via dkimpy).

    The signature covers the standard header set (:func:`dkim_header_list`), with From signed twice,
    and the body as DATA carries it (:func:`~.outstream.signing_view`: a lone CR in the body is a
    CRLF on the wire, and is signed as one). The result is a ``bytes -> bytes`` function that also
    has ``sign_stream``, for a large message read in pieces (:func:`sign_wire_stream`), which signs
    a message exactly as the function does.
    """
    return _KeySigner(domain, selector, private_key)


#: How many From addresses :func:`dkim_from_domains` considers (a message with more is unusual).
MAX_DKIM_FROM_DOMAINS = 5


def dkim_from_domains(mime: bytes) -> list[str]:
    """The RFC5322.From domains of ``mime`` (lower-case, no trailing dot, in order, at most
    :data:`MAX_DKIM_FROM_DOMAINS`), read with the same header parser the signer uses, from the
    header block alone (:func:`dkim_header_part`).

    Never raises: an unreadable message has no domains, and is signed with the default key.
    """
    import dkim

    try:
        headers, _body = dkim.rfc822_parse(dkim_header_part(mime))
        values = [
            value.decode("utf-8", "replace") for name, value in headers if name.lower() == b"from"
        ]
        found: list[str] = []
        for _display, address in getaddresses(values):
            _, at, domain = address.rpartition("@")
            domain = domain.strip().lower().rstrip(".")
            if not domain.isascii():  # (RFC 6376: a key and its ``d=`` are named by the A-label)
                with contextlib.suppress(ValueError):
                    domain = domain_a_label(domain)
            if at and domain and domain not in found:
                found.append(domain)
            if len(found) >= MAX_DKIM_FROM_DOMAINS:
                break
        return found
    except Exception:  # noqa: BLE001 - dkimpy / the address parser: garbage in, no domain out
        return []


class _DomainSigner:
    """:func:`make_domain_dkim_signer`'s signer: the signer of the message's From domain, as a
    ``bytes -> bytes`` function and, for a message read in pieces, :meth:`sign_stream`."""

    def __init__(self, signers: Mapping[str, DkimSigner], default: DkimSigner | None) -> None:
        self._signers = signers
        self._default = default

    def _signer_for(self, domains: list[str]) -> DkimSigner | None:
        for domain in domains:
            labels = domain.split(".")
            for start in range(len(labels) - 1):
                signer = self._signers.get(".".join(labels[start:]))
                if signer is not None:
                    return signer
        return self._default

    def __call__(self, mime: bytes) -> bytes:
        signer = self._signer_for(dkim_from_domains(mime))
        return signer(mime) if signer is not None else mime

    def sign_stream(self, stream: WireStream) -> bytes | None:
        """The DKIM-Signature header to put in front of the message of ``stream``: ``b""`` when no
        key is for it (it is relayed unsigned), ``None`` when the signer chosen for it cannot sign
        in pieces (a test's own function): the relay then reads the message whole."""
        signer = self._signer_for(dkim_from_domains(stream.header_block))
        if signer is None:
            return b""
        sign_stream = getattr(signer, "sign_stream", None)
        return sign_stream(stream) if sign_stream is not None else None


def make_domain_dkim_signer(
    signers: Mapping[str, DkimSigner], default: DkimSigner | None = None
) -> DkimSigner:
    """A signer that signs with the key of the message's RFC5322.From domain.

    ``signers`` maps a domain to its signer. The From domains are tried in order, each exactly and
    then its parent domains (a key for ``example.com`` signs ``From: a@mail.example.com`` with
    ``d=example.com``, which DMARC's relaxed alignment accepts); the first with a key wins. A
    message from a domain with no key is signed by ``default`` (the primary key), or relayed
    unsigned when there is none, which is what a deployment with a single key did before.

    Like :func:`make_dkim_signer`'s, the result has ``sign_stream`` for a large message read in
    pieces (it signs in pieces when the signer it chooses can).
    """
    return _DomainSigner(signers, default)


def smarthost_sender(
    host: str,
    port: int = 587,
    *,
    username: str | None = None,
    password: str | None = None,
    start_tls: bool = True,
    tls_context: ssl.SSLContext | None = None,
    local_hostname: str | None = None,
) -> Sender:
    """A Sender that relays through an authenticated smarthost.

    start_tls=True is the deliberate default for submission ports (:587); note
    aiosmtplib needs ``use_tls``, not ``start_tls``, if an implicit-TLS port
    (e.g. SES :465) is ever wanted. ``tls_context`` overrides certificate trust
    (tests hand in a private CA); None keeps the system trust store.
    ``local_hostname`` is the EHLO/HELO name; None (the default) keeps
    aiosmtplib's own ``socket.getfqdn()`` fallback, so leaving it unset is
    byte-identical to before this parameter existed.

    Returns per-recipient outcomes (a recipient is accepted iff it is absent
    from aiosmtplib's ``errors`` map); raises for whole-connection failures
    (AUTH, connect, EHLO) that aiosmtplib cannot express per-recipient — the
    relay's :func:`_classify_exception` classifies those. The Sender is a
    :class:`StreamingSender`: a large message may be handed to it as a
    :class:`~.outstream.StreamedMessage`.
    """

    async def send(
        envelope_from: str, recipients: list[str], mime: bytes | StreamedMessage
    ) -> dict[str, RecipientOutcome]:
        info = SessionInfo(host=host)
        try:
            errors, _ = await _smtp_send(
                mime,
                sender=envelope_from,
                recipients=recipients,
                info=info,
                hostname=host,
                port=port,
                username=username,
                password=password,
                start_tls=start_tls,
                tls_context=tls_context,
                local_hostname=local_hostname,
            )
        except Exception as exc:
            # The relay classifies it; keep the connection's provenance for the log line.
            setattr(exc, "session_info", info)  # noqa: B010
            raise
        outcomes: dict[str, RecipientOutcome] = {}
        for r in recipients:
            resp = errors.get(r)
            if resp is None:
                outcomes[r] = RecipientOutcome(Disposition.ACCEPTED, session=info)
            else:
                disp = Disposition.PERMANENT if 500 <= resp.code < 600 else Disposition.TRANSIENT
                outcomes[r] = RecipientOutcome(disp, resp.code, f"{resp.code} {resp.message}", info)
        return outcomes

    return StreamingSender(send)


def direct_mx_sender(
    *,
    helo_name: str | None,
    port: int = 25,
    timeout: float = 60.0,
    resolve: Callable[[str], list[str]] | None = None,
    source_ip: str | None = None,
) -> Sender:
    """A Sender that resolves each recipient's MX and delivers straight to it.

    No smarthost: this is the self-hosted MTA path — group recipients by
    domain, resolve each domain's MX (off-loop, see :mod:`.mx`), and relay to
    the hosts in preference order on port 25 with opportunistic, unverified
    STARTTLS (``start_tls=None`` lets aiosmtplib upgrade only if the peer
    advertises it; ``validate_certs=False`` because most receiving MTAs on
    the public Internet present certificates no local trust store recognizes
    — MTA-STS/DANE verified TLS is deferred, see the outbound-relay spec).

    ``source_ip``, when set, binds the local socket to that address (aiosmtplib's
    ``source_address``), forcing that address family for the connection — used to
    pin IPv4 outbound and the source IP for PTR/SPF alignment; a rare IPv6-only MX
    would then be unreachable, an accepted trade-off given the PTR situation. None
    (the default) keeps the OS default and is byte-identical to before this
    parameter existed.

    Every outcome (DNS verdict, connect failure, RCPT/MAIL/DATA reply) is
    expressed as a per-recipient :class:`RecipientOutcome` and returned in a
    ``{recipient: RecipientOutcome}`` map — accepted, transient, or permanent
    — covering every recipient handed in. This function is TOTAL: it never
    raises, not an aggregate ``aiosmtplib.SMTPRecipientsRefused`` and not any
    other exception. Recipients are grouped and attempted PER DOMAIN (one
    connection per domain, see below), and ANYTHING a domain's attempt
    raises — a resolver error the injected ``resolve`` didn't shape as
    :class:`.mx.MxResolutionError` (production's :func:`.mx.resolve_mx` never
    does, but an injected test/future resolver may not honor that contract),
    an ``aiosmtplib`` exception this function doesn't enumerate above (e.g.
    ``SMTPNotSupported``), or concretely aiosmtplib's
    ``SMTPProtocol.execute_command`` raising a bare ``ValueError`` when a
    recipient or the envelope sender contains a CR/LF (an inbox-rule
    forward/redirect address is stored verbatim from client-supplied XML and
    can contain one) — is caught by an outermost per-domain safety net and
    reclassified (via :func:`_classify_exception`, so a genuinely permanent
    verdict still fails immediately rather than retrying for the full queue
    lifetime) into a FAILURE outcome for only THAT domain's recipients.
    Recipients of every OTHER domain already resolved in this call keep their
    real, already-recorded outcome: one poisoned domain can never abort the
    loop and discard outcomes already recorded (including ACCEPTED) for other
    domains, which would otherwise cause the relay to re-deliver (duplicate
    mail) or, once retries are exhausted, falsely bounce mail that was in
    fact delivered — exactly what the module docstring promises never
    happens.

    A domain's recipients that the host refuses with ``452 4.5.3`` (too many recipients in this
    transaction; Microsoft 365 does it after the first) are sent in new transactions on the same
    connection while each makes progress (:func:`_further_rounds`), so the one attempt delivers to
    them all; what is left is transient as before. This changes none of the promises above: the
    rounds never raise, and an accepted recipient is never asked about again.

    ``resolve`` is injectable for tests (defaults to :func:`.mx.resolve_mx`);
    it is always awaited via ``asyncio.to_thread`` since dnspython is
    blocking.

    The Sender is a :class:`StreamingSender`: a large message may be handed to
    it as a :class:`~.outstream.StreamedMessage`, which each connection (each
    domain, each MX tried) reads afresh from the stored copy.
    """
    resolve_fn = resolve or resolve_mx

    async def send(
        envelope_from: str, recipients: list[str], mime: bytes | StreamedMessage
    ) -> dict[str, RecipientOutcome]:
        source_address = (source_ip, 0) if source_ip else None
        by_domain: dict[str, list[str]] = defaultdict(list)
        for recipient in recipients:
            by_domain[_mx_domain(recipient)].append(recipient)

        outcomes: dict[str, RecipientOutcome] = {}
        for domain, rcpts in by_domain.items():
            try:
                try:
                    hosts = await asyncio.to_thread(resolve_fn, domain)
                except MxResolutionError as exc:
                    disp = Disposition.PERMANENT if 500 <= exc.code < 600 else Disposition.TRANSIENT
                    for r in rcpts:
                        outcomes[r] = RecipientOutcome(disp, exc.code, f"{exc.code} {exc.text}")
                    continue

                settled = False
                last_error = "no MX host reachable"
                last_info: SessionInfo | None = None
                for host in hosts:
                    info = last_info = SessionInfo(host=host)
                    try:
                        errors, _ = await _smtp_send(
                            mime,
                            sender=envelope_from,
                            recipients=rcpts,
                            info=info,
                            hostname=host,
                            port=port,
                            local_hostname=helo_name,
                            start_tls=None,
                            validate_certs=False,
                            timeout=timeout,
                            source_address=source_address,
                        )
                    except (aiosmtplib.SMTPConnectError, aiosmtplib.SMTPHeloError) as exc:
                        # Session-setup trouble (connect refused/timed out, bad
                        # greeting banner, EHLO error): config/server trouble, not
                        # a verdict on the message — try the next MX.
                        last_error = str(exc)
                        continue
                    except aiosmtplib.SMTPResponseException as exc:
                        # A reachable host's MAIL/DATA/SENDER verdict is
                        # definitive — do not try a secondary MX.
                        disp = (
                            Disposition.PERMANENT
                            if 500 <= exc.code < 600
                            else Disposition.TRANSIENT
                        )
                        for r in rcpts:
                            outcomes[r] = RecipientOutcome(
                                disp, exc.code, f"{exc.code} {exc.message}", info
                            )
                        settled = True
                        break
                    except aiosmtplib.SMTPRecipientsRefused as exc:
                        # A reachable host refused every recipient — also definitive.
                        for refused in exc.recipients:
                            disp = (
                                Disposition.PERMANENT
                                if 500 <= refused.code < 600
                                else Disposition.TRANSIENT
                            )
                            outcomes[refused.recipient] = RecipientOutcome(
                                disp, refused.code, f"{refused.code} {refused.message}", info
                            )
                        settled = True
                        break
                    except (
                        aiosmtplib.SMTPServerDisconnected,
                        aiosmtplib.SMTPTimeoutError,
                        OSError,
                    ) as exc:
                        # Mid-conversation drop, read timeout, or a getaddrinfo
                        # failure on this host — try the next MX.
                        last_error = str(exc)
                        continue
                    else:
                        for r in rcpts:
                            resp = errors.get(r)
                            if resp is None:
                                outcomes[r] = RecipientOutcome(Disposition.ACCEPTED, session=info)
                            else:
                                disp = (
                                    Disposition.PERMANENT
                                    if 500 <= resp.code < 600
                                    else Disposition.TRANSIENT
                                )
                                outcomes[r] = RecipientOutcome(
                                    disp, resp.code, f"{resp.code} {resp.message}", info
                                )
                        settled = True
                        break
                if not settled:
                    # Every MX host was unreachable/transiently broken: force a
                    # 4xx verdict so a stale 5xx banner from a prior host can
                    # never leak a permanent failure.
                    for r in rcpts:
                        outcomes[r] = RecipientOutcome(
                            Disposition.TRANSIENT, 451, f"4.4.1 {last_error}", last_info
                        )
            except Exception as exc:  # noqa: BLE001 - outermost per-domain safety net; see
                # docstring. This try wraps BOTH the resolve_fn call above and the
                # per-host loop below, so it catches anything NOT already handled
                # by a specific except clause: a resolver error the injected
                # `resolve` didn't shape as MxResolutionError, an aiosmtplib
                # exception not enumerated above (e.g. SMTPNotSupported), and
                # concretely aiosmtplib's SMTPProtocol.execute_command raising a
                # bare ValueError("...prohibited control character...") when an
                # inbox-rule forward/redirect address (stored verbatim from
                # client-supplied XML) or the envelope sender contains a CR/LF.
                # None of these may escape this function: letting one escape
                # would lose the `outcomes` already recorded for domains
                # processed earlier in this loop — process_once's fallback
                # classifier applies ONE verdict to every pending recipient of
                # the whole message, re-delivering (duplicate mail) or, once
                # retries run out, falsely bouncing recipients of other domains
                # that were already ACCEPTED. Scope the damage to exactly this
                # domain's recipients instead. Reclassify via
                # _classify_exception rather than a flat TRANSIENT: it already
                # reduces to TRANSIENT for a bare ValueError (a CRLF-poisoned
                # address keeps failing here on every retry rather than being
                # silently dropped — a separate, pre-existing concern about
                # validating rule-stored addresses at write time) while still
                # honoring a genuinely permanent verdict (e.g. an
                # SMTPRecipientsRefused/SMTPResponseException reaching here from
                # an unenumerated path) immediately rather than retrying it for
                # the full queue lifetime.
                outcomes.update(_classify_exception(exc, rcpts))

        return outcomes

    return StreamingSender(send)


def _permanent_failure(exc: BaseException) -> bool:
    """True when a relay attempt failed with a permanent verdict on the message.

    [RFC 5321] §4.2.1: a 5yz reply is a permanent negative completion —
    retrying the identical transaction cannot succeed, so the message FAILs on
    first sight instead of burning the retry budget. Session-setup failures
    (AUTH, EHLO, connect banner) are config or server trouble, never a verdict
    on the message, and stay retryable even with a 5xx code. aiosmtplib raises
    SMTPRecipientsRefused when every RCPT was refused (each carrying its own
    code) and code-bearing SMTPResponseException subclasses for MAIL/DATA.
    """
    if isinstance(
        exc,
        aiosmtplib.SMTPAuthenticationError
        | aiosmtplib.SMTPHeloError
        | aiosmtplib.SMTPConnectResponseError,
    ):
        return False
    if isinstance(exc, aiosmtplib.SMTPRecipientsRefused):
        return bool(exc.recipients) and all(500 <= r.code < 600 for r in exc.recipients)
    if isinstance(exc, aiosmtplib.SMTPResponseException):
        return 500 <= exc.code < 600
    return False


def _error_string(exc: BaseException) -> str:
    """A readable diagnostic for last_error / the DSN Diagnostic-Code field.

    aiosmtplib's ``str()`` forms are repr-like (``(553, 'msg')``); reshape them
    into the familiar ``code message`` SMTP reply text.
    """
    if isinstance(exc, aiosmtplib.SMTPRecipientsRefused):
        return "; ".join(f"{r.code} {r.message} (<{r.recipient}>)" for r in exc.recipients)
    if isinstance(exc, aiosmtplib.SMTPResponseException):
        return f"{exc.code} {exc.message}"
    return str(exc)


def _classify_exception(exc: BaseException, recipients: list[str]) -> dict[str, RecipientOutcome]:
    """Turn a RAISED aiosmtplib exception into per-recipient outcomes.

    Reproduces the OLD whole-message verdict so any raising sender (the real
    smarthost path on total failure, the stub senders in existing tests, and
    unexpected bugs) behaves identically to before per-recipient tracking.
    """
    if isinstance(exc, aiosmtplib.SMTPRecipientsRefused):
        result: dict[str, RecipientOutcome] = {}
        for refused in exc.recipients:
            disp = Disposition.PERMANENT if 500 <= refused.code < 600 else Disposition.TRANSIENT
            result[refused.recipient] = RecipientOutcome(
                disp,
                refused.code,
                f"{refused.code} {refused.message}",
                getattr(exc, "session_info", None),
            )
        for r in recipients:  # any recipient the exception didn't enumerate -> transient
            result.setdefault(
                r,
                RecipientOutcome(
                    Disposition.TRANSIENT,
                    None,
                    _error_string(exc),
                    getattr(exc, "session_info", None),
                ),
            )
        return result
    disp = Disposition.PERMANENT if _permanent_failure(exc) else Disposition.TRANSIENT
    code = exc.code if isinstance(exc, aiosmtplib.SMTPResponseException) else None
    diag = _error_string(exc)
    session = getattr(exc, "session_info", None)
    return {r: RecipientOutcome(disp, code, diag, session) for r in recipients}


@dataclass(slots=True)
class _SettleResult:
    failed: list[
        tuple[str, str | None]
    ]  # recipients that transitioned to FAILED this pass, w/ diag
    fully_sent: bool  # terminal SENT (every recipient accepted, none failed)
    next_attempt_at: datetime | None = None  # when the retry is due; None = no retry pending


#: [RFC 5321] §4.5.4.1: a sending SMTP server's retry period "generally needs
#: to be at least 4-5 days". 5 days is the upper end of that range and matches
#: common MTA practice (Postfix's ``maximal_queue_lifetime`` and Sendmail's
#: ``Timeout.queuereturn`` both default to 5d) — the more conservative choice
#: given this relay has no smarthost behind it to absorb a retry the way an
#: MSA-fronted deployment would.
DEFAULT_MAX_QUEUE_AGE = timedelta(days=5)


_ADDRESS_LIKE = re.compile(r"\S*@\S*")
_ENHANCED = re.compile(r"^\s*([245]\.\d{1,3}\.\d{1,3})\b")


def _safe_domain(address: str) -> str:
    """The domain of ``address`` for a log line: lower-case, and only letters, digits, dots and
    hyphens (anything else, such as a control character, would let an address forge log lines)."""
    domain = address.rpartition("@")[2].strip().lower().rstrip(".")
    return domain if re.fullmatch(r"[a-z0-9.-]{1,253}", domain) else "invalid"


def _mask_reply_text(text: str | None) -> str:
    """A remote reply text fit for a log line: anything that looks like an address is masked,
    control characters and quotes are dropped, and it is cut short."""
    if not text:
        return ""
    masked = _ADDRESS_LIKE.sub("<addr>", text)
    masked = re.sub(r"[^\x20-\x7e]+", " ", masked).replace('"', "'")
    return " ".join(masked.split())[:100]


def _front_of(mime: bytes, payload: bytes) -> bytes:
    """What a signer put in front of ``mime`` to make ``payload`` (``b""`` when ``payload`` is not
    ``mime`` with something in front of it: the message went out unsigned)."""
    if payload == mime or not payload.endswith(mime):
        return b""
    return payload[: len(payload) - len(mime)]


def _signature_label(signature: bytes | None) -> str:
    """``d=<domain>/s=<selector>`` of the DKIM-Signature a signer put in front of a message, or
    ``unsigned`` (``signature`` None means the signer failed)."""
    if signature is None:
        return "failed"
    head = re.sub(rb"\r?\n[ \t]+", b" ", signature)
    domain = re.search(rb"[;\s]d=([^;\s]+)", head)
    selector = re.search(rb"[;\s]s=([^;\s]+)", head)
    if domain is None:
        return "unsigned"
    return "d={}/s={}".format(
        domain.group(1).decode("ascii", "replace"),
        selector.group(1).decode("ascii", "replace") if selector else "?",
    )


def _result_text(outcome: RecipientOutcome) -> tuple[str, str]:
    """``(result, text)`` for the log line: ``250 2.0.0`` and the masked reply text."""
    session = outcome.session
    if outcome.disposition is Disposition.ACCEPTED:
        code = session.reply_code if session else None
        text = session.reply_text if session else None
    else:
        code = outcome.code
        text = outcome.diagnostic
        if text and code is not None and text.startswith(f"{code} "):
            text = text[len(str(code)) + 1 :]
    match = _ENHANCED.match(text or "")
    return f"{code if code is not None else '-'} {match.group(1) if match else '-'}", (
        _mask_reply_text(text)
    )


class _ReadError(Exception):
    """The stored message could not be read: a database error, or it changed under the relay. That
    is trouble with this attempt (a deferral), not a verdict on the message (a signing failure)."""


def _reading(pieces: Iterator[bytes]) -> Iterator[bytes]:
    """``pieces`` with what goes wrong in reading them made a :class:`_ReadError`, so that a
    failure of the signer is told from one of the database."""
    try:
        yield from pieces
    except Exception as exc:  # noqa: BLE001 - whatever the database or the row did
        raise _ReadError(type(exc).__name__) from exc


def _unread(message: _DueMessage, exc: BaseException, original: bytes | None) -> _Relayed:
    """The verdict on an attempt at a message that could not be read: every pending recipient is
    deferred, for the row is still there to be tried again (``original`` is what the relay had read
    of it, if anything). What the database said is logged, not put in a report."""
    logger.error(
        "outbound: could not read the stored message of id=%s (%s); deferring it",
        message.id,
        type(exc).__name__,
        exc_info=exc,
    )
    outcomes = {
        r: RecipientOutcome(
            Disposition.TRANSIENT,
            None,
            f"could not read the stored message ({type(exc).__name__})",
        )
        for r in message.pending
    }
    return _Relayed(outcomes, original, None)


def _sign_in_pieces(signer: DkimSigner, source: BlobSource | StoredSource) -> bytes | None:
    """The DKIM-Signature ``signer`` would put in front of the stored message ``source``, made from
    its pieces (``b""`` when it leaves the message unsigned), or ``None`` when that cannot be done
    in pieces: the signer has no ``sign_stream``, or the message has a header block that is too
    long, or has a lone CR. Runs on a worker thread. A message that cannot be read raises
    :class:`_ReadError`."""
    sign_stream = getattr(signer, "sign_stream", None)
    if sign_stream is None:
        return None
    stream = WireStream.read(_reading(source.pieces()))
    if stream is None:
        return None
    try:
        return sign_stream(stream)
    finally:
        stream.close()


class OutboundRelay:
    """Drains and retries the :class:`OutboundMessage` queue (see :meth:`process_once`).

    Give-up policy — when do still-pending recipients of a message get declared FAILED and
    bounced? Two independent bounds, EITHER of which ends the retry loop for a message (see
    :meth:`_settle`):

    - **Queue lifetime** (``max_queue_age``, wall-clock age since ``OutboundMessage.created_at``)
      is the REAL bound. [RFC 5321] §4.5.4.1 requires "at least 4-5 days" before a sending MTA
      declares non-delivery. The previous design used an ATTEMPT COUNT instead (5 attempts on an
      exponential backoff capped at 1 hour) — that gives up after ~1 hour, roughly two orders of
      magnitude short of the RFC, and turns ordinary transient trouble (a receiving MTA down for a
      morning, greylisting, a DNS blip on the recipient side) into real, silent mail loss: a hard
      NDR telling the user their message failed when it would have gone through on the next retry.
      An attempt count is the wrong variable for this at all — at a 1-hour backoff cap, honouring
      the RFC via attempts alone would mean ~120 attempts, which is really "keep retrying for N
      days" spelled awkwardly.
    - **Attempt count** (``max_attempts``) is kept, but demoted to a belt-and-braces backstop, not
      the real bound. At the same capped backoff (``min(3600, 60 * 2**attempts)``), the default
      5-day ``max_queue_age`` is reached after roughly 124 attempts (~6 attempts ramping to the
      1-hour cap over ~2 hours, then ~118 further hourly attempts) — so the default ``max_attempts``
      is set comfortably above that (200), and in practice the queue-lifetime bound is what fires.
      It still exists to cap runaway retrying (e.g. a future backoff-computation bug) even if the
      lifetime check somehow never tripped, and a caller that passes a SMALL ``max_attempts``
      explicitly (as several tests do, to force a bounce quickly rather than waiting days) still
      gets exactly that tighter cap — either bound alone ends the loop.

    ``attempts`` keeps incrementing regardless of which bound is in play: it is still the backoff
    input (``_settle``) and useful diagnostics, independent of its now-secondary role as a give-up
    trigger.

    A PERMANENT (5xx) verdict is unaffected by either bound — it fails that recipient immediately
    on first sight (see :meth:`_settle`), never waiting out an attempt count OR a queue lifetime.
    """

    def __init__(
        self,
        factory: sessionmaker[Session],
        sender: Sender,
        *,
        dkim_signer: DkimSigner | None = None,
        batch_size: int = 20,
        max_attempts: int = 200,
        max_queue_age: timedelta = DEFAULT_MAX_QUEUE_AGE,
        bus: NotificationBus | None = None,
        read_factory: sessionmaker[Session] | None = None,
        config: Config | None = None,
    ) -> None:
        self._factory = factory
        #: What the relay READS through: the queue (:meth:`_load_due`) and the row a bounce is made
        #: of (:meth:`_generate_dsn`). They only read, so with the read-only factory neither asks
        #: for the database's one write lock, which a megabyte of mail used to hold for them;
        #: without (``None``), ``factory``, as before. What the relay writes (:meth:`_settle`, the
        #: report it delivers) is always through ``factory``.
        self._reader = read_factory if read_factory is not None else factory
        self._sender = sender
        self._dkim_signer = dkim_signer
        self._batch_size = batch_size
        self._max_attempts = max_attempts
        self._max_queue_age = max_queue_age
        # Threaded in (rather than accepting next-sync lag) so a generated DSN
        # wakes the sender's waiting Ping/IDLE like any inbound delivery.
        self._bus = bus
        #: What composing a rule's redirect needs (its ARC seal: the DKIM key and the authserv-id);
        #: ``None`` composes it unsealed (see :meth:`_compose_pending`).
        self._config = config
        # A producer's commit wakes the relay at once (see wake()).
        self._loop: asyncio.AbstractEventLoop | None = None
        self._wake_event: asyncio.Event | None = None
        self._pass_lock: asyncio.Lock | None = None
        #: message id -> what the sender answered and the database has not yet taken (_finish)
        self._owed: dict[int, _Owed] = {}
        _add_outbound_waker(factory, self.wake)
        #: The deferred reclaim of the blob store: a pass of it runs
        #: after the sends of every pass of :meth:`run`, and a commit that made more than a
        #: mebibyte of garbage wakes the loop to run one (see ``store/garbage.py``).
        self._reclaimer = Reclaimer(factory, read_factory=read_factory)
        add_garbage_waker(factory, self.wake)

    def wake(self) -> None:
        """Ask the running loop (:meth:`run`) for a pass now. Safe from any thread; a no-op until
        the loop is running (the interval pass picks the message up then). Wakes coalesce into
        one flag, and a wake during a pass makes exactly one more pass after it."""
        loop, event = self._loop, self._wake_event
        if loop is None or event is None:
            return
        with contextlib.suppress(RuntimeError):  # the loop is closed (shutdown)
            loop.call_soon_threadsafe(event.set)

    async def run(self, interval: float) -> None:
        """Run passes forever: one at once, then one per ``interval`` or per :meth:`wake`,
        whichever is first. A failed pass is logged and the worker keeps going. Retries keep
        their backoff -- a pass only picks up rows whose ``next_attempt_at`` has come.

        Each pass ends with a pass of the blob store's reclaim (``store/garbage.py``): the garbage
        a delete, a replaced draft or a settle left is deleted here, after the sends, in batches
        of its own off the event loop. It never raises, and a failure of it costs the sends
        nothing. Cancelling the loop tells a pass that is running to stop at its next batch."""
        self._loop = asyncio.get_running_loop()
        self._wake_event = event = asyncio.Event()
        while True:
            event.clear()  # a wake from here on, even mid-pass, earns one more pass
            try:
                await self.process_once()
            except Exception as exc:  # noqa: BLE001 - keep the worker alive
                logger.exception("relay error: %s: %s", type(exc).__name__, exc)
            try:
                await self._reclaimer.run_pass()
            except Exception as exc:  # noqa: BLE001 - keep the worker alive
                logger.exception("reclaim error: %s: %s", type(exc).__name__, exc)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(event.wait(), interval)

    def _load_due(self) -> list[_DueMessage]:
        """The messages due now, up to ``batch_size`` of them, oldest first, WITHOUT their bytes:
        each row's length (``mime_len`` of a row in the blob store's form; of one the previous
        release queued, SQLite answers ``length()`` of its old column from the record's header,
        without reading the blob) is what the relay needs to know how to send it. The relay reads a
        message when it reaches it (:meth:`_read_message`), one at a time. The batch held up to
        twenty of them whole for the length of the pass, each read by a SELECT of its own beside the
        one that found the rows."""
        now = datetime.now(UTC)
        with session_scope(self._reader) as session:
            rows = session.execute(
                select(OutboundMessage, OutboundMessage.mime_blob.size_sql())
                .where(
                    OutboundMessage.state == OutboundState.QUEUED,
                    (OutboundMessage.next_attempt_at.is_(None))
                    | (OutboundMessage.next_attempt_at <= now),
                )
                # Deterministic FIFO-ish ordering rather than leaving batch
                # composition to whatever order the backend happens to return
                # (SQLite, absent an ORDER BY, tends to hand back rows in
                # insertion/rowid order — which is exactly why a permanently
                # un-signable poison row at the head of the table used to be
                # retried first on every tick, forever, before this and the
                # process_once per-message signing fix: now a poisoned row
                # simply FAILs on its one attempt and later ids get their
                # turn). id is monotonically increasing (autoincrement PK), so
                # this is also just "oldest queued message first".
                .order_by(OutboundMessage.id)
                .limit(self._batch_size)
            ).all()
            result: list[_DueMessage] = []
            for row, size in rows:
                recipients = list(json.loads(row.envelope_to))
                status = _parse_recipient_status(row.recipient_status, recipients)
                pending = [r for r, s in status.items() if s.state is _RecipientState.PENDING]
                if pending:
                    result.append(
                        _DueMessage(
                            id=row.id,
                            sender=row.envelope_from,
                            pending=pending,
                            attempts=row.attempts,
                            mailbox_id=row.mailbox_id,
                            size=size or 0,
                        )
                    )
            return result

    def _blob_engine(self) -> Engine | None:
        """The engine a large message is read through in pieces: the one behind the factory the
        relay reads with (``main()``'s read-only engine, or the write engine when there is no read
        factory), or ``None`` for a factory not made over an engine."""
        bind = self._reader.kw.get("bind")
        return bind if isinstance(bind, Engine) else None

    def _streams(self, message: _DueMessage) -> bool:
        """Whether ``message`` goes through the relay in pieces: it is :data:`STREAM_BYTES` or more,
        the sender takes a :class:`~.outstream.StreamedMessage` (it is a :class:`StreamingSender`:
        a test's own function is handed ``bytes``), and so does the signer, when the message is
        to be signed at all. Anything else is read whole, as it always was."""
        if message.size < STREAM_BYTES or not isinstance(self._sender, StreamingSender):
            return False
        signer = None if message.is_third_party else self._dkim_signer
        return signer is None or callable(getattr(signer, "sign_stream", None))

    def _read_message(self, message: _DueMessage) -> _Stored | None:
        """Read what the relay needs of ``message`` before it sends it, on a worker thread: the
        head of a message that goes in pieces (the header block, through its first blank line), or
        the whole message. ``None`` when the row has gone since the queue was read (``pyexchange-
        admin empty-mailbox`` removes queued rows).

        The head is what a report of a failure is made of: the stored copy is let go of by the
        final settle, which comes before the report, so what the report needs is read first. A
        message whose header block is over the limit, or that cannot be read in pieces (not a
        SQLite engine; the row went), is read whole below.
        """
        engine = self._blob_engine() if self._streams(message) else None
        if engine is not None:
            try:
                source = self._source(engine, message)
                head = None if source is None else source.head()
            except Exception:  # noqa: BLE001 - the whole read below says whether the row is there
                logger.debug("outbound: no head of id=%s in pieces", message.id, exc_info=True)
                source, head = None, None
            if source is not None and head is not None:
                return _Stored(original=head, source=source)
        mime = self._read_blob(message.id)
        return None if mime is None else _Stored(original=mime, mime=mime)

    def _source(self, engine: Engine, message: _DueMessage) -> BlobSource | StoredSource | None:
        """The reader of the stored message of ``message`` in pieces: a row in the blob store's form
        is read as its header block (taken from the row here, in a read transaction that ends
        before the pieces are read) and the pieces of its body; a row the previous release queued,
        which the backfill has not converted, as the pieces of its old column. ``None`` when the row
        has gone since the queue was read."""
        with session_scope(self._reader) as session:
            row = session.execute(
                select(
                    OutboundMessage.mime_head, OutboundMessage.body_id, OutboundMessage.mime_len
                ).where(OutboundMessage.id == message.id)
            ).first()
        if row is None:
            return None
        head, body_id, length = row
        if head is None:
            return BlobSource(engine, message.id, message.size)
        return StoredSource(engine, bytes(head), body_id, (length or 0) - len(head))

    def _read_blob(self, row_id: int) -> bytes | None:
        """The stored message of a row whole, or ``None`` when the row is not there."""
        with session_scope(self._reader) as session:
            return OutboundMessage.mime_blob.read_row(session, row_id)

    def _settle(self, message_id: int, outcomes: dict[str, RecipientOutcome]) -> _SettleResult:
        """Merge one attempt's per-recipient outcomes into the row, recompute the message state,
        and return the recipients that just became FAILED (for the DSN) + whether the whole row
        is SENT.

        A recipient is terminal once SENT or FAILED and is never regressed. A PERMANENT (5xx)
        verdict FAILs that recipient right here, on first sight, regardless of either bound below.
        The message stays QUEUED while any OTHER recipient is still PENDING and neither give-up
        bound has tripped; once one has (see :class:`OutboundRelay`'s docstring for how the queue-
        lifetime and attempt-count bounds coexist), the still-pending recipients are declared
        FAILED (5.4.7 delivery-time-expired, [RFC 3463] §3.5 — the honest verdict whichever bound
        fired: the message just plain took too long/too many tries). Each recipient transitions to
        FAILED at most once, so it is bounced exactly once."""
        with session_scope(self._factory) as session:
            row = session.get(OutboundMessage, message_id)
            if row is None:
                return _SettleResult([], False)
            recipients = list(json.loads(row.envelope_to))
            status = _parse_recipient_status(row.recipient_status, recipients)

            newly_failed: list[tuple[str, str | None]] = []
            for r, outcome in outcomes.items():
                st = status.get(r)
                if st is None or st.state is not _RecipientState.PENDING:
                    continue  # ignore stray/terminal recipients — never regress
                if outcome.disposition is Disposition.ACCEPTED:
                    st.state, st.code, st.diag = _RecipientState.SENT, outcome.code, None
                elif outcome.disposition is Disposition.PERMANENT:
                    st.state, st.code, st.diag = (
                        _RecipientState.FAILED,
                        outcome.code,
                        outcome.diagnostic,
                    )
                    newly_failed.append((r, outcome.diagnostic))
                else:  # TRANSIENT — stays pending, record latest code/diag for last_error/backoff
                    st.code, st.diag = outcome.code, outcome.diagnostic

            row.attempts += 1
            diags = [s.diag for s in status.values() if s.diag]
            row.last_error = "; ".join(dict.fromkeys(diags)) if diags else None

            still_pending = [r for r, s in status.items() if s.state is _RecipientState.PENDING]
            # Two independent give-up bounds, EITHER of which exhausts the retry budget — see
            # OutboundRelay's class docstring for why max_queue_age is the real one and
            # max_attempts a belt-and-braces backstop.
            attempts_exhausted = row.attempts >= self._max_attempts
            lifetime_expired = datetime.now(UTC) - row.created_at >= self._max_queue_age
            if still_pending and (attempts_exhausted or lifetime_expired):
                reason = (
                    "delivery attempts exhausted" if attempts_exhausted else "delivery time expired"
                )
                for r in still_pending:
                    st = status[r]
                    st.state = _RecipientState.FAILED
                    st.diag = st.diag or reason
                    newly_failed.append((r, st.diag))
                still_pending = []

            if still_pending:
                backoff = min(3600, 60 * 2**row.attempts)
                row.next_attempt_at = datetime.now(UTC) + timedelta(seconds=backoff)
                row.state = OutboundState.QUEUED
            else:
                any_failed = any(s.state is _RecipientState.FAILED for s in status.values())
                row.state = OutboundState.FAILED if any_failed else OutboundState.SENT

            row.recipient_status = _dump_recipient_status(status)
            if not still_pending:
                # Every recipient is settled: nothing reads the stored copy again (a report of a
                # failure is made from what the relay read before it sent: _generate_dsn). The row
                # stays, for it is the ClientId record of a retried send. The copy is set to nothing
                # in the UPDATE that settles the row, which then writes no more than its columns;
                # any other UPDATE of it rewrote the whole message inside SQLite (2 x its size in
                # memory, the 61 MiB row 5.4 s under contention). An interim settle (a recipient
                # still pending) keeps the copy: the retry sends it.
                row.mime_blob = b""
            return _SettleResult(
                newly_failed,
                row.state == OutboundState.SENT and not newly_failed,
                row.next_attempt_at if row.state == OutboundState.QUEUED else None,
            )

    def _generate_dsn(
        self, message_id: int, failed: list[tuple[str, str | None]], original: bytes | None = None
    ) -> list[Key]:
        """Deliver the NDR for a FAILED message into the sender's Inbox.

        Local delivery only — the DSN is never inserted into the
        OutboundMessage queue, so it can never relay, fail, and bounce again.
        Bounces only the permanently-failed recipients (each with its own
        diagnostic), never the recipients already accepted. Skipped when the
        sender has no local mailbox (``mailbox_id`` NULL) or :func:`build_dsn`
        suppresses (the failed message is itself a report or auto-submitted,
        [RFC 3834] §2). Returns the notification keys to fire.

        Three steps, so that the database's one write lock is held only for the last (the row was
        read, the report built from a parse of the WHOLE original -- many MiB -- and delivered in
        one write transaction):

        * READ, on the read-only engine: the failed row and, unless ``original`` is given, its
          message. The session is closed before the next step, since a snapshot held through the
          build would stop every checkpoint.
        * BUILD, no session: the report, from the original's header block alone, and its reading
          for delivery (:func:`~pyexchangeserver.delivery.prepare_delivery`).
        * WRITE, one short transaction: the row and the mailbox are looked up again, since either
          may have gone meanwhile -- there is then nobody to report to, as when one transaction
          covered all three -- and the report is stored.

        ``original`` is what the relay read of the message before it sent it (the message, or its
        header block through the first blank line: all :func:`~.dsn.build_dsn` reads). The settle
        that made the row FAILED has let go of the stored copy by now, so the report cannot be made
        from the row; without ``original`` it is (a caller that settled nothing, such as a test).
        """
        with session_scope(self._reader) as session:
            row = session.get(OutboundMessage, message_id)
            if row is None or row.mailbox_id is None:
                return []
            mailbox_id = row.mailbox_id
            if session.get(Mailbox, mailbox_id) is None:
                return []
            sender, arrival = row.envelope_from, row.created_at
            if original is None:
                original = row.mime_blob
        dsn = build_dsn(original, sender=sender, failed=failed, arrival=arrival)
        if dsn is None:
            return []
        prepared = prepare_delivery(dsn)
        with session_scope(self._factory) as session:
            if session.get(OutboundMessage, message_id) is None:
                return []
            mailbox = session.get(Mailbox, mailbox_id)
            if mailbox is None:
                return []
            # No wake= threading: a DSN is an Auto-Submitted IPM.Note, so the
            # delivery hook (OOF/delegate fan-out) can never produce secondary
            # deliveries on this path — there are no extra wake keys to collect.
            store_delivery(session, mailbox, prepared)
            inbox = folder_by_role(session, mailbox.id, SpecialFolder.INBOX)
            return [] if inbox is None else [(mailbox.id, inbox.fid)]

    async def _attempt(
        self, message: _DueMessage, payload: bytes | StreamedMessage
    ) -> dict[str, RecipientOutcome]:
        """One relay attempt: the sender's verdict for each pending recipient. ``payload`` is the
        signed message, as ``bytes`` or, for a :class:`StreamingSender`, a
        :class:`~.outstream.StreamedMessage`.

        A recipient (or sender) address that could not travel in one SMTP command -- a CR, LF or
        NUL in it -- is refused here without being sent: whoever queued it (the submit paths drop
        such addresses already; the iMIP, auto-reply and SRS paths queue rows directly), the relay
        is the last place to stop it becoming a second SMTP command.
        """
        refused = {
            r: RecipientOutcome(Disposition.PERMANENT, 553, "553 5.1.3 invalid address")
            for r in message.pending
            if unsafe_envelope_address(r) or unsafe_envelope_address(message.sender)
        }
        sendable = [r for r in message.pending if r not in refused]
        if not sendable:
            return refused
        # One RCPT per mailbox: recipients that differ only in case are handed to the Sender once
        # (under their first spelling) and share its verdict, so the message is relayed -- and a
        # failure bounced -- once however the rows were queued.
        distinct = unique_addresses(sendable)
        try:
            if isinstance(payload, StreamedMessage):
                assert isinstance(self._sender, StreamingSender)  # the only one handed this
                outcomes = await self._sender(message.sender, distinct, payload)
            else:
                outcomes = await self._sender(message.sender, distinct, payload)
        except Exception as exc:  # noqa: BLE001 - any raise becomes a whole-batch verdict
            outcomes = _classify_exception(exc, distinct)
        if outcomes is None:
            # A void, pre-per-recipient Sender (a legacy stub, or any Sender that
            # only implements the old raise-on-failure contract): no raise means
            # every recipient succeeded, mirroring the old all-or-nothing contract.
            outcomes = {r: RecipientOutcome(Disposition.ACCEPTED) for r in distinct}
        first = {mailbox_key(r): r for r in distinct}
        for recipient in sendable:
            verdict = outcomes.get(first[mailbox_key(recipient)])
            if verdict is not None:
                outcomes[recipient] = verdict
        return {**outcomes, **refused}

    async def process_once(self) -> int:
        """Attempt every due message once; return the number FULLY sent (all recipients
        accepted).

        Passes never overlap: a second caller waits for the first, so a row is never relayed twice
        at once."""
        if self._pass_lock is None:
            self._pass_lock = asyncio.Lock()
        async with self._pass_lock:
            return await self._process_once()

    async def _compose_pending(self) -> None:
        """Compose the rule sends nobody composed, before the queue is read, so that what this
        fills is relayed in the same pass.

        A rule's forward, redirect or reply is recorded by its delivery as a ``composing`` row and
        composed by that delivery's caller just after the commit
        (:mod:`pyexchangeserver.pendingsend`). A row that is still ``composing`` once the caller's
        grace has run out (a server that was stopped, a failure after the commit, a caller with no
        composing step) is composed here from the stored message, one at a time, each claimed first
        so that it is composed once. Nothing here may stop the pass: whatever is wrong with a row
        is that row's (:func:`~pyexchangeserver.pendingsend.compose_stored_send` ends it), and a
        failure of this step is logged and the queue is relayed as ever.
        """
        # lazy: pendingsend imports smtp.submission, which imports this module
        from ..pendingsend import compose_stored_send_steps, due_pending_ids
        from ..slotsteps import run_steps

        try:
            ids = await asyncio.to_thread(due_pending_ids, self._reader, self._batch_size)
        except Exception:  # noqa: BLE001 - the queue still has to be relayed
            logger.exception("outbound: could not look for rule sends to compose")
            return
        for row_id in ids:
            try:
                # (a message that needs a large-message slot waits for it on the event loop, with
                # no worker held)
                await run_steps(
                    compose_stored_send_steps,
                    self._factory,
                    self._reader,
                    row_id,
                    config=self._config,
                )
            except Exception:  # noqa: BLE001 - one row that cannot be composed stops no other
                logger.exception("outbound: rule send %s could not be composed", row_id)

    async def _release_scheduled(self) -> None:
        """Release the scheduled messages whose time has come
        (:mod:`pyexchangeserver.scheduledsend`), before the queue is read, so that what this sends
        is relayed in the same pass. Each is claimed first and sent in a transaction of its own
        that also ends its row, so it goes out once; nothing here may stop the pass: whatever is
        wrong with a row is that row's (it ends ``failed`` with the reason), and a failure of this
        step is logged."""
        # lazy: scheduledsend imports smtp.submission, which imports this module
        from ..scheduledsend import due_ids, release_steps
        from ..slotsteps import run_steps

        try:
            ids = await asyncio.to_thread(due_ids, self._reader, self._batch_size)
        except Exception:  # noqa: BLE001 - the queue still has to be relayed
            logger.exception("outbound: could not look for scheduled messages that are due")
            return
        for row_id in ids:
            try:
                await run_steps(
                    release_steps, self._factory, self._reader, row_id, config=self._config
                )
            except Exception:  # noqa: BLE001 - one row that cannot be released stops no other
                logger.exception("outbound: scheduled message %s could not be released", row_id)

    async def _process_once(self) -> int:
        await self._release_scheduled()
        await self._compose_pending()
        # (what an earlier pass could not finish after the sender had answered: before anything is
        # sent again)
        for message_id in list(self._owed):
            owed = self._owed[message_id]
            if owed.result is not None and not await self._finish(owed):
                break
        due = await asyncio.to_thread(self._load_due)
        sent = 0
        for message in due:
            owed = self._owed.get(message.id)
            if owed is None:
                started = time.monotonic()
                relayed = await self._relay_one(message)
                if relayed is None:
                    continue  # the row has gone since the queue was read: nothing to send or settle
                elapsed_ms = int((time.monotonic() - started) * 1000)
                owed = self._owed[message.id] = _Owed(message, relayed, elapsed_ms)
            # The message is sent. Its verdicts are kept until they are settled, so a settle that
            # fails (a full disk, a lock held too long) is retried and the message is not sent
            # again by the next pass. While the database is at fault the passes go no further than
            # this row, which keeps the order of the queue.
            if not await self._finish(owed):
                break
            if owed.result is not None and owed.result.fully_sent:
                sent += 1
        return sent

    async def _finish(self, owed: _Owed) -> bool:
        """Settle what the sender answered, then report the failures (the DSN) and log the attempt;
        each step once however many passes it takes. ``owed`` is forgotten when everything is done;
        a step that failed is tried again by the next pass.

        False when the pass should end here: the database failed (it is full, or locked), as it
        would for the rows behind this one. Whatever else goes wrong with a row is that row's, and
        no reason to keep everybody's mail waiting behind it."""
        message, relayed = owed.message, owed.relayed
        try:
            if owed.result is None:
                owed.result = await asyncio.to_thread(self._settle, message.id, relayed.outcomes)
            result = owed.result
            if result.failed and not owed.reported:
                owed.dsn_keys = await asyncio.to_thread(
                    self._generate_dsn, message.id, result.failed, relayed.original
                )
                owed.reported = True
                for key in owed.dsn_keys:
                    if self._bus is not None:
                        self._bus.notify(key)
        except Exception as exc:  # noqa: BLE001 - the sender has answered: never again for this
            logger.exception(
                "outbound: could not settle or report the attempt for id=%s; retrying it next pass",
                message.id,
            )
            return not isinstance(exc, SQLAlchemyError | sqlite3.Error | OSError)
        try:
            self._log_attempt(
                message,
                relayed.signature,
                relayed.outcomes,
                result,
                bool(owed.dsn_keys),
                owed.elapsed_ms,
            )
        except Exception:  # noqa: BLE001 - a log line must never cost a delivery its settle
            logger.exception("outbound: could not log the attempt for id=%s", message.id)
        del self._owed[message.id]
        return True

    async def _relay_one(self, message: _DueMessage) -> _Relayed | None:
        """Read one message, sign it, and hand it to the sender: the verdict for each of its
        pending recipients, with what a report of a failure needs of it (:class:`_Relayed`).
        ``None`` when its row has gone since the queue was read.

        One message is in memory at a time (the whole of it, or the pieces of a large one), and
        everything that can go wrong with THIS message is this message's verdict, never a reason to
        abort the pass.
        """
        try:
            stored = await asyncio.to_thread(self._read_message, message)
        except Exception as exc:  # noqa: BLE001 - one message that cannot be read stops no other
            return _unread(message, exc, None)
        if stored is None:
            return None
        try:
            signed = await self._sign(message, stored)
        except _ReadError as exc:
            return _unread(message, exc.__cause__ or exc, stored.original)
        except Exception as exc:  # noqa: BLE001 - a signing failure is THIS message's
            # verdict, not a reason to abort the rest of the batch. Before
            # this, the signer call sat outside the try/except below, so a
            # raise here unwound process_once entirely: the row was never
            # _settle'd (attempts never incremented, state stayed QUEUED),
            # _load_due has no other ordering to fall back on, and the
            # SAME poison row would be picked up first again next tick —
            # forever. dkim.sign is reachable with attacker-controlled
            # bytes: smtp/inbound.py's SRS relay branch queues an
            # OutboundMessage whose mime_blob is the inbound DATA
            # VERBATIM, so anyone holding a valid SRS address can submit
            # an empty or malformed body and stall outbound mail for
            # every user. (That row is no longer signed at all, see
            # _sign; the guard stays for any other signing failure.)
            # A message that cannot be signed must not be
            # relayed unsigned either (that would silently downgrade the
            # security posture) — so this is PERMANENT, not TRANSIENT:
            # retrying would just re-run the same deterministic signer
            # over the same bytes and fail identically, burning the
            # attempt budget before bouncing instead of bouncing on sight.
            # _settle FAILs every pending recipient in one pass and
            # _generate_dsn bounces them to the sender exactly once; for
            # an SRS relay row (mailbox_id is None) _generate_dsn already
            # returns [] — no DSN, no crash, the row just leaves the
            # queue as FAILED.
            logger.exception(
                "DKIM signing failed for outbound message id=%s; failing permanently "
                "rather than stalling the queue",
                message.id,
            )
            return _Relayed(
                {
                    r: RecipientOutcome(Disposition.PERMANENT, None, f"signing failed: {exc}")
                    for r in message.pending
                },
                stored.original,
                None,
            )
        if signed is None:
            return None
        payload, signature = signed
        return _Relayed(await self._attempt(message, payload), stored.original, signature)

    async def _sign(
        self, message: _DueMessage, stored: _Stored
    ) -> tuple[bytes | StreamedMessage, bytes] | None:
        """The message to hand the sender, and the DKIM-Signature put in front of it (``b""`` when
        it is not signed). ``bytes`` (the signed message whole) unless the message is read in pieces
        and the signer can sign it so, when it is a :class:`~.outstream.StreamedMessage`. ``None``
        when the row has gone while the message was being read.

        dkimpy canonicalizes and hashes the whole message (a 32 MB body costs ~0.8 s): on a worker
        thread, so the SMTP / HTTP listeners sharing this loop keep answering while it runs. The
        signer is a pure function of the bytes (no store session, no shared state), so it is safe on
        any thread. A signer that signs in pieces reads them on that thread too.

        A relayed bounce (smtp/inbound.py's SRS relay) is a message passed on for a third party:
        somebody else wrote it, and anyone holding a return address chose its bytes -- including a
        From of our own domain -- so our key must not vouch for it. It goes out as it came in.
        """
        signer = None if message.is_third_party else self._dkim_signer
        if stored.source is not None:
            signature = (
                b""
                if signer is None
                else await asyncio.to_thread(_sign_in_pieces, signer, stored.source)
            )
            if signature is not None:
                return StreamedMessage(signature, stored.source), signature
            # the signer cannot sign it in pieces (a test's own, or a message with a lone CR in
            # its header block): the whole message, as it always was
            try:
                mime = await asyncio.to_thread(self._read_blob, message.id)
            except Exception as exc:  # noqa: BLE001 - a database error is no signing failure
                raise _ReadError(type(exc).__name__) from exc
            if mime is None:
                return None
        else:
            assert stored.mime is not None
            mime = stored.mime
        payload = mime if signer is None else await asyncio.to_thread(signer, mime)
        return payload, _front_of(mime, payload)

    def _log_attempt(
        self,
        message: _DueMessage,
        signature: bytes | None,
        outcomes: dict[str, RecipientOutcome],
        result: _SettleResult,
        dsn_generated: bool,
        elapsed_ms: int,
    ) -> None:
        """One ``outbound:`` line per (recipient domain, result, MX) of this attempt.
        ``signature`` is what was put in front of the message (``None``: the signer failed), which
        is all the line says of the message: it is made without the message.

        INFO when delivered, WARNING when deferred or failed. Recipient DOMAINS only, never a
        local part; no body, header value or credential; reply text with address-like tokens
        masked. Example::

            outbound: id=12 attempt=1 to=gmail.com(1) mx=gmail-smtp-in.l.google.com
            ip=142.250.1.26 tls=TLSv1.3 dkim=d=example.net/s=default result=250 2.0.0 ms=312
            text="OK 17 - gsmtp"
        """
        failed = {r for r, _diag in result.failed}
        dkim = _signature_label(signature)
        groups: dict[tuple[str, str, str | None, str | None], list[str]] = defaultdict(list)
        samples: dict[tuple[str, str, str | None, str | None], RecipientOutcome] = {}
        for recipient in message.pending:
            outcome = outcomes.get(recipient)
            if outcome is None:
                continue
            if recipient in failed:
                status = "failed"
            elif outcome.disposition is Disposition.ACCEPTED:
                status = "delivered"
            else:
                status = "deferred"
            session = outcome.session
            key = (
                _safe_domain(recipient),
                status,
                session.host if session else None,
                session.ip if session else None,
            )
            groups[key].append(recipient)
            samples.setdefault(key, outcome)
        for (domain, status, host, ip), recipients in groups.items():
            outcome = samples[(domain, status, host, ip)]
            session = outcome.session
            code_text, text = _result_text(outcome)
            tls = (session.tls if session and session.tls else "no TLS") if session and ip else "-"
            ms = session.ms if session and session.ms is not None else elapsed_ms
            line = (
                f"outbound: id={message.id} attempt={message.attempts + 1} "
                f"to={domain}({len(recipients)}) mx={_mask_host(host)} ip={ip or '-'} tls={tls} "
                f"dkim={dkim} result={code_text} ms={ms}"
            )
            if status == "deferred" and result.next_attempt_at is not None:
                line += f" retry_at={result.next_attempt_at.astimezone(UTC):%Y-%m-%dT%H:%M:%SZ}"
            elif status == "failed":
                line += f" dsn={'generated' if dsn_generated else 'none'}"
            if text:
                line += f' text="{text}"'
            logger.log(logging.INFO if status == "delivered" else logging.WARNING, "%s", line)


def _mask_host(host: str | None) -> str:
    if not host:
        return "-"
    return host if re.fullmatch(r"[A-Za-z0-9._:\[\]-]{1,255}", host) else "invalid"


class _OutboundWakers:
    """The callbacks to run after a commit that queued mail, held WEAKLY: the relay owns its
    factory (and so this object, which hangs off the factory), never the other way round."""

    def __init__(self) -> None:
        self.callbacks: list[weakref.WeakMethod[Callable[[], None]]] = []

    def live(self) -> list[Callable[[], None]]:
        """The callbacks whose relay is still alive; the dead ones are dropped."""
        alive: list[Callable[[], None]] = []
        kept: list[weakref.WeakMethod[Callable[[], None]]] = []
        for ref in self.callbacks:
            callback = ref()
            if callback is not None:
                alive.append(callback)
                kept.append(ref)
        self.callbacks[:] = kept
        return alive


_QUEUED_FLAG = "pyexchange_outbound_queued"
_WAKERS_ATTR = "_pyexchange_outbound_wakers"


def _was_composing_now_queued(row: OutboundMessage) -> bool:
    """Whether ``row`` was a ``composing`` rule send and this flush made it ``queued``: the fill of
    a rule send (:mod:`pyexchangeserver.pendingsend`), an UPDATE and not an INSERT,
    which the relay must hear about as it hears about every other row that is queued. (A row the
    relay settles back to ``queued`` for a retry was ``queued`` before: no change, no wake.)"""
    history = inspect(row).attrs.state.history
    return OutboundState.QUEUED in history.added and OutboundState.COMPOSING in history.deleted


def _add_outbound_waker(factory: sessionmaker[Session], callback: Callable[[], None]) -> None:
    """Call ``callback()`` after every commit through ``factory`` that queued an
    :class:`OutboundMessage` -- whichever producer (SMTP submission, SRS forward, iMIP, auto-reply,
    EWS/EAS send) and whichever thread committed. It runs AFTER the commit, so the relay finds the
    row when it wakes."""
    wakers: _OutboundWakers | None = getattr(factory, _WAKERS_ATTR, None)
    if wakers is None:
        wakers = _OutboundWakers()
        setattr(factory, _WAKERS_ATTR, wakers)  # noqa: B010 - state lives on the factory itself

        def after_flush(session: Session, _context: object) -> None:
            if any(isinstance(obj, OutboundMessage) for obj in session.new) or any(
                isinstance(obj, OutboundMessage) and _was_composing_now_queued(obj)
                for obj in session.dirty
            ):
                session.info[_QUEUED_FLAG] = True

        def after_commit(session: Session) -> None:
            if session.in_nested_transaction():
                return
            if session.info.pop(_QUEUED_FLAG, None):
                for callback in wakers.live():
                    try:
                        callback()
                    except Exception:  # noqa: BLE001 - the commit already happened
                        logger.exception("outbound waker %r failed", callback)

        def after_transaction_end(session: Session, transaction: SessionTransaction) -> None:
            if transaction.parent is None:
                session.info.pop(_QUEUED_FLAG, None)

        event.listen(factory, "after_flush", after_flush)
        event.listen(factory, "after_commit", after_commit)
        event.listen(factory, "after_transaction_end", after_transaction_end)
    wakers.callbacks.append(weakref.WeakMethod(callback))  # type: ignore[arg-type]
