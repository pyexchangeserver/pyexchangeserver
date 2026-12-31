"""SMTP's DATA stage with one buffer, in place of aiosmtpd's one object per line.

aiosmtpd 1.4.6's ``smtp_DATA`` keeps every line it reads in a ``bytearray`` of its own (330,000
objects for a 12 MiB message of base64 lines, 1.8 x the message), joins them into
``original_content`` (1.0 x, with an array of buffer views of the lines built beside it by
``bytes.join``), and only then lets the lines go. The stage peaks at 2.8 to 3.9 x the message
before any project code has run (the test's ``tracemalloc`` count
sees the buffer views too). That is the floor of ports 25, 587 and 465, over the 3 x target of a
send's peak.

:class:`DataStageSMTP` replaces that one method and nothing else. The protocol is aiosmtpd's, line
for line: the same checks before the 354, the same lines (CRLF-framed by the reader's
``readuntil(b"\\r\\n")``), the same refusal of a message over the size limit, the same hook call,
the same state resets and replies, at the same moments. What differs is where a recorded line goes:
un-stuffed, straight into one growing ``io.BytesIO``, whose ``getvalue()`` hands that very buffer
over, cut to its length in place and not copied. The handler is given one ``bytes``, which is both
``envelope.content`` and ``original_content`` (as it is with aiosmtpd's ``decode_data=False``), and
the stage peaks at the message (the buffer grows by an eighth at a time, so at most 1.125 x until it
is cut).

Two things differ from aiosmtpd, neither on the wire:

* a message's lines are not logged. aiosmtpd logs each at DEBUG (``DATA readline: ...``); the
  content of a message does not belong in a log. That a message was refused does: one line says who
  wrote to how many, and why, because the client is the only one the reply tells. The same goes for
  one that aiosmtpd refuses at ``MAIL FROM``, for the size it declares (``SIZE=``).
* nothing is kept twice while a line has not ended. aiosmtpd appends every chunk of a long line to
  a list that it empties only at the next line end (a stream with none is held whole, whatever the
  size limit says); here a chunk goes into the message as it comes, under the size limit.

Two things differ on the wire, on purpose. The first is the length of a line. aiosmtpd refuses a
message for good (``500 Line too long``) when a line of it has more than 1,000 characters. That is
the length every server must take, not the most one may take: RFC 5321 section 4.5.3.1 asks for no
limit where that is possible. Ordinary programs write such lines (HTML in one line, the
``References`` of a long thread in classic Outlook), other servers take them, and nobody here would
learn that the mail was turned away. The reader still holds no more than its limit: a longer line
comes from it in pieces, which are recorded one after the other. The size limit and the memory
budget count them as they count lines.

The second is the session timeout.
aiosmtpd arms it (``timeout``, 300 s) when it reads a command and never again while DATA is read, so
a whole message had to arrive within five minutes of the DATA command: 48 MiB needs 1.3 Mbit/s, and
a phone on a slow uplink was cut off mid-message. :meth:`DataStageSMTP.data_received` re-arms it
each time bytes arrive while a message is being read, so there it is an idle timeout: the same 300 s
with nothing received. A client that stops sending mid-DATA is cut 300 s after its last byte (it was
300 s after the DATA command, however much it had sent), and, as aiosmtpd cuts an idle client,
without a reply (aiosmtpd logs ``connection timeout``, and the DATA reader ``Connection lost during
DATA``). Nothing else about the session's timeouts changes: 300 s between commands, and no more for
a handler that takes long.

``smtp_DATA`` copies the structure of aiosmtpd's and uses its private pieces (``_reader``,
``_writer``, ``_handle_hooks``, ``_decode_data``, ``_set_post_data_state``,
``_call_handler_hook``, ``_DataState``), and ``data_received`` re-arms the timer through its
``_reset_timeout``, so ``aiosmtpd`` is pinned exactly in pyproject.toml. Move the pin on purpose:
read the new version's ``smtp_DATA`` against this file, then change it in pyproject.toml, in uv.lock
and in tests/sending/test_data_stage.py together (the equivalence tests there compare this
class with aiosmtpd's own, stream by stream).

Every listener class derives from it: :class:`~.diagnostics.ThreadedAuthSMTP`, which
:class:`~.diagnostics.QuietSMTP`, :class:`~.limits.GuardedSMTP` and the 465 classes of ``msa.py``
build on, and ``__main__``'s plain listener builds it directly. One override serves ports 25, 587
and 465, with and without a guard.

It also reads the parameters of ``MAIL FROM`` and ``RCPT TO`` (``_getparams``, private too), for
``AUTH=``, which aiosmtpd refuses, and to log what it refuses.
"""

from __future__ import annotations

import asyncio
import io
import logging
from collections.abc import Sequence
from typing import Any, Protocol
from warnings import warn

from aiosmtpd.smtp import MISSING, SMTP, _DataState, syntax

#: aiosmtpd's own logger, so that the one line this stage logs stays where it was (the server shows
#: nothing of ``mail.log`` below WARNING: ``__main__._configure_logging``).
log = logging.getLogger("mail.log")
logger = logging.getLogger(__name__)

#: The most a message may be on port 25, which carries internet mail and the scanner's
#: authenticated submission (one listener, one limit): aiosmtpd's own default, 2**25, written down
#: so that no listener leaves its number to the library. Internet senders stay limited, because
#: aiosmtpd holds an unauthenticated message in memory until it is delivered. It is also the SIZE
#: the port's EHLO advertises.
MX_DATA_SIZE_LIMIT = 32 * 1024 * 1024
#: The most a message may be on the submission ports, 587 (STARTTLS) and 465 (implicit TLS), guarded
#: or not: 48 MiB, since a large send is cheap. Five 5 MB photos are a 34 MB
#: message, which 32 MiB refused; a web send of the 35 MiB of attachments the web allows is 47.9
#: MiB. The SIZE their EHLO advertises, and the number a ``MAIL FROM ... SIZE=`` is held to.
MSA_DATA_SIZE_LIMIT = 48 * 1024 * 1024

#: The process-wide budget of message data that DATA stages hold (see ``limits``) is reserved in
#: steps of this many bytes, not per line: a lock per 1 KB line of a 32 MiB message would be 30,000
#: acquisitions.
DATA_RESERVE_STEP = 256 * 1024
REFUSE_DATA_MEMORY = "451 4.3.2 Too much mail is arriving at once, try again later"

#: The parameters of ``MAIL FROM`` that aiosmtpd acts on (it knows none of ``RCPT TO``).
_MAIL_PARAMETERS = frozenset({"BODY", "SIZE", "SMTPUTF8"})


def _has_stray_byte(text: str) -> bool:
    """Whether a command line holds a byte that is not UTF-8 (aiosmtpd reads it with
    ``surrogateescape`` once SMTPUTF8 is on, and a reply that quotes it could not be encoded)."""
    return not text.isascii() and any("\udc80" <= ch <= "\udcff" for ch in text)


class DataBudget(Protocol):
    """What a process-wide ceiling on the DATA stages gives :meth:`DataStageSMTP.smtp_DATA`."""

    def reserve(self, size: int) -> bool:
        """Room for ``size`` more bytes of message in memory (``False``: none)."""

    def release(self, size: int) -> None:
        """Give back what was reserved."""

    def timeout(self) -> float | None:
        """Seconds one DATA stage may take, or ``None`` for no limit."""


class DataStageSMTP(SMTP):
    """aiosmtpd's ``SMTP`` whose DATA command reads the message into one buffer (see above), with
    an idle timeout while it does."""

    #: Whether ``smtp_DATA`` is reading a message: from its 354 to the terminator (or to the end of
    #: the session). :meth:`data_received` re-arms the session timer only then.
    _reading_data = False

    #: The process-wide ceiling on the DATA stages (``GuardedSMTP`` sets one from its guard; a
    #: plain ``DataStageSMTP`` has none), see :class:`DataBudget`.
    data_budget: DataBudget | None = None

    #: Whether the command being read is ``MAIL FROM``, and the size it declares when that is over
    #: the limit (else 0).
    _reading_mail = False
    _too_large = 0
    #: Whether a parameter that is not known has been logged for this session.
    _unknown_logged = False

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        """Every listener offers SMTPUTF8 (RFC 6531), on top of the 8BITMIME that ``decode_data``
        False already offers: a command line is then read as UTF-8, and an address may be
        internationalised. A caller may still pass ``enable_SMTPUTF8=False``."""
        kwargs.setdefault("enable_SMTPUTF8", True)
        super().__init__(*args, **kwargs)

    @syntax("MAIL FROM: <address>", extended=" [SP <mail-parameters>]")
    async def smtp_MAIL(self, arg: str | None) -> None:  # noqa: N802 - aiosmtpd name
        if arg is not None and _has_stray_byte(arg):
            await self.push("501 5.6.7 Error: the address is not valid UTF-8")
            return
        self._reading_mail = True
        self._too_large = 0
        try:
            await super().smtp_MAIL(arg)
        finally:
            self._reading_mail = False
        if self._too_large:
            sender, _ = self._getaddr(self._strip_command_keyword("FROM:", arg or "") or "")
            logger.info(
                "%r message refused (MAIL FROM): from=%r size=%d: 552 over the limit of %d",
                self.session.peer if self.session is not None else None,
                sender,
                self._too_large,
                self.data_size_limit,
            )

    @syntax("RCPT TO: <address>", extended=" [SP <mail-parameters>]")
    async def smtp_RCPT(self, arg: str | None) -> None:  # noqa: N802 - aiosmtpd name
        if arg is not None and _has_stray_byte(arg):
            await self.push("501 5.6.7 Error: the address is not valid UTF-8")
            return
        await super().smtp_RCPT(arg)

    def _getparams(self, params: Sequence[str]) -> dict[str, str | bool] | None:
        """The parameters after the address of ``MAIL FROM`` or ``RCPT TO``. aiosmtpd refuses the
        command for good (555) when one is left that it does not know.

        ``AUTH=`` of ``MAIL FROM`` it does not know. A server that offers AUTH must take it from
        anybody, signed in or not (RFC 4954 section 5), and Microsoft's servers write ``AUTH=<>``
        to one that does: such mail went back to its sender. It names who first handed the message
        in, on the word of the client alone. Nothing here asks for that, so it is dropped.

        A parameter that will be refused is logged by its name, once a session: nothing else says
        that such mail was turned away (aiosmtpd's own log is off). What it cannot read at all (a
        name with a hyphen) it refuses as bad syntax (501), and nothing is logged."""
        found = super()._getparams(params)
        if found is None:
            return None
        if self._reading_mail and isinstance(found.get("AUTH"), str):
            del found["AUTH"]
        size = found.get("SIZE") if self._reading_mail else None
        if isinstance(size, str) and size.isdecimal() and self.data_size_limit:
            self._too_large = int(size) if int(size) > self.data_size_limit else 0
        unknown = found.keys() - (_MAIL_PARAMETERS if self._reading_mail else frozenset())
        if unknown and not self._unknown_logged:
            self._unknown_logged = True
            logger.info(
                "%r %s refused: unknown parameter %s",
                self.session.peer if self.session is not None else None,
                "MAIL FROM" if self._reading_mail else "RCPT TO",
                ", ".join(sorted(unknown))[:100],
            )
        return found

    def data_received(self, data: bytes) -> None:
        """Bytes arrived. While a message is being read they re-arm the session timer, so the
        timeout there is an idle one: aiosmtpd arms it when it reads a command and never again
        until the next, so a message that took longer than the timeout to arrive was cut off
        whatever it had sent. Outside DATA nothing is re-armed: a command re-arms it when it is
        complete (aiosmtpd), half a command does not, and bytes that arrive while the handler is
        working on a finished message do not either."""
        if self._reading_data:
            self._reset_timeout()
        super().data_received(data)

    @syntax("DATA")
    async def smtp_DATA(self, arg: str | None) -> None:  # noqa: N802 - aiosmtpd name
        if await self.check_helo_needed():
            return
        if await self.check_auth_needed("DATA"):
            return
        assert self.envelope is not None
        if not self.envelope.rcpt_tos:
            await self.push("503 Error: need RCPT command")
            return
        if arg:
            await self.push("501 Syntax: DATA")
            return

        await self.push("354 End data with <CR><LF>.<CR><LF>")
        # The recorded lines, un-stuffed, as they are read; ``None`` once the message is refused.
        buffer: io.BytesIO | None = io.BytesIO()
        num_bytes = 0
        limit = self.data_size_limit
        # A piece of a line that is not over is pending: what follows is no start of a line, so a
        # ``.`` line is no terminator then.
        pending = False
        state = _DataState.NOMINAL
        # Bytes taken from the process-wide budget for what the buffer holds, and whether the
        # budget ran out (the message is then read to its end and answered 451).
        reserved = 0
        no_room = False
        # The bytes of the message re-arm the session timer from here to the terminator.
        self._reading_data = True
        budget = self.data_budget
        timeout = budget.timeout() if budget is not None else None

        def timed_out() -> None:
            # The idle timer is re-armed by every byte, so a client that trickles one now and then
            # would keep its buffer for ever: hang up.
            log.info("DATA took too long: dropping the connection")
            if isinstance(self.transport, asyncio.WriteTransport):
                self.transport.abort()
            elif self.transport is not None:
                self.transport.close()

        timer = (
            asyncio.get_running_loop().call_later(timeout, timed_out)
            if timeout is not None
            else None
        )
        try:
            while self.transport is not None:
                # Since eof_received cancels this coroutine, readuntil() can never raise
                # asyncio.IncompleteReadError.
                try:
                    # https://datatracker.ietf.org/doc/html/rfc5321#section-2.3.8
                    line: bytes = await self._reader.readuntil(b"\r\n")
                except asyncio.CancelledError:
                    # The connection got reset during the DATA command.
                    log.info("Connection lost during DATA")
                    self._writer.close()
                    raise
                except asyncio.LimitOverrunError as e:
                    # The line is longer than the reader holds: a piece of it, without its end.
                    line = await self._reader.read(e.consumed)
                # A lone dot at the start of a line signals the end of DATA.
                if not pending and line == b".\r\n":
                    break
                num_bytes += len(line)
                if state == _DataState.NOMINAL and limit and num_bytes > limit:
                    state = _DataState.TOO_MUCH
                    buffer = None
                # Record data only if the state is NOMINAL.
                if state == _DataState.NOMINAL:
                    assert buffer is not None
                    # Remove the transparency dot of RFC 5321 section 4.5.2: the first byte of a
                    # line that starts with one, and nothing else (a piece from the middle of a
                    # line may start with a dot of the text).
                    buffer.write(line[1:] if not pending and line.startswith(b".") else line)
                    while buffer.tell() > reserved:  # (a piece may be larger than one step)
                        if budget is not None and not budget.reserve(DATA_RESERVE_STEP):
                            no_room = True
                            state = _DataState.TOO_MUCH
                            buffer = None
                            break
                        reserved += DATA_RESERVE_STEP
                pending = not line.endswith(b"\r\n")
                del line  # (a piece can be a quarter of a MiB: not held while the next is awaited)
        finally:
            self._reading_data = False
            if timer is not None:
                timer.cancel()
            # What the buffer held is the handler's from here (one message, bounded by the slots
            # of the delivery); the budget is for the reading.
            if budget is not None:
                budget.release(reserved)

        # Day of reckoning: the out-of-nominal situation.
        if state != _DataState.NOMINAL:
            reply = REFUSE_DATA_MEMORY if no_room else "552 Error: Too much mail data"
            logger.info(
                "%r message refused (DATA): from=%r rcpts=%d size=%d: %s",
                self.session.peer if self.session is not None else None,
                self.envelope.mail_from,
                len(self.envelope.rcpt_tos),
                num_bytes,
                reply,
            )
            await self.push(reply)
            self._set_post_data_state()
            return

        assert not pending
        assert buffer is not None
        # ``getvalue()`` cuts the buffer to its length in place and returns it: no copy.
        original_content: bytes = buffer.getvalue()
        # Discard the BytesIO immediately (the message lives on as ``original_content``).
        buffer = None

        content: str | bytes
        if self._decode_data:
            if self.enable_SMTPUTF8:
                content = original_content.decode("utf-8", errors="surrogateescape")
            else:
                try:
                    content = original_content.decode("ascii", errors="strict")
                except UnicodeDecodeError:
                    # enable_SMTPUTF8 is false, so the server explicitly does not want non-ASCII,
                    # and the client sent it anyway. aiosmtpd does not reset the envelope here
                    # either: the transaction stays open.
                    await self.push("500 Error: strict ASCII mode")
                    return
        else:
            content = original_content
        self.envelope.content = content
        self.envelope.original_content = original_content
        # The envelope is the handler's now. This frame stays suspended for as long as the hook
        # runs, and its two names would keep the message alive through all of it, whatever the
        # handler does with the envelope (an inbound delivery takes the message
        # out of it and lets the original go as soon as it has made the one it stores). Nothing
        # below reads the names: the deprecated ``process_message`` is given the envelope's.
        del content, original_content

        # Call the new API first if it is implemented.
        if "DATA" in self._handle_hooks:
            status = await self._call_handler_hook("DATA")
        else:
            # Backward compatibility: the deprecated ``process_message``.
            status = MISSING
            if hasattr(self.event_handler, "process_message"):
                warn(
                    "Use handler.handle_DATA() instead of .process_message()",
                    DeprecationWarning,
                    stacklevel=2,
                )
                assert self.session is not None
                args = (
                    self.session.peer,
                    self.envelope.mail_from,
                    self.envelope.rcpt_tos,
                    self.envelope.content,
                )
                if asyncio.iscoroutinefunction(self.event_handler.process_message):
                    status = await self.event_handler.process_message(*args)
                else:
                    status = self.event_handler.process_message(*args)
                # The deprecated API can return None: that means the default status.
                if status is None:
                    status = MISSING
        self._set_post_data_state()
        await self.push("250 OK" if status is MISSING else status)
