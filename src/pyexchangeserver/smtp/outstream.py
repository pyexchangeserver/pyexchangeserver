"""A stored message on its way out in pieces: the relay's streaming path.

A message of a megabyte or more used to go through the relay as ``bytes`` several times over: the
row's blob read into Python (and SQLite's own copy beside it), dkimpy's three parses of it (a list
of every line, and the body joined again), the signature put in front of it, and aiosmtplib's three
copies of it in ``execute_data_command`` (line endings made CRLF, a period doubled, the end marker
added). One message of 8 MiB peaked at about seven times its size, and two of the largest sends with
the relay did not fit the box. Here the same
message is read, signed and written a piece at a time:

* :class:`BlobSource` reads the stored message with SQLite's incremental blob I/O. Each piece is a
  short read of its own, so no read snapshot is held while the far end is slow (a snapshot held
  through a long send would stop every checkpoint, Litestream's included).
* :class:`WireStream` cuts the header block off the front of the pieces and hands the rest on as the
  wire will carry it, which is what a DKIM signature has to cover: :class:`SimpleBodyHash` is the
  body hash of dkimpy's ``simple`` body canonicalization, taken over those pieces.
* :class:`StreamedMessage` is what a :class:`~pyexchangeserver.smtp.outbound.Sender` is handed in
  place of ``bytes``: the signature to put in front of the stored message, and the message.
  :class:`WireEncoder` writes it as aiosmtplib's ``execute_data_command`` would have written it
  whole, byte for byte, and :func:`send_streamed` is aiosmtplib's ``SMTP.sendmail`` with that
  writer in place of ``SMTP.data``: the same commands in the same order, the same exceptions.

This module reaches into aiosmtplib's internals (``SMTPProtocol._command_lock``, ``write``,
``_drain_helper`` and ``read_response``; ``SMTP._ehlo_or_helo_if_needed`` and ``_send_recipients``)
and copies what ``sendmail`` and ``execute_data_command`` do, so aiosmtplib is pinned to the version
this was written against (pyproject.toml; ``tests/sending/test_relay_stream.py`` fails when
the installed one differs). A new version is read against this file before its pin is moved.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import re
import sqlite3
from collections.abc import Generator, Iterable, Iterator, Sequence
from typing import Protocol

import aiosmtplib
from aiosmtplib import (
    SMTPDataError,
    SMTPRecipientsRefused,
    SMTPResponse,
    SMTPResponseException,
    SMTPServerDisconnected,
    SMTPStatus,
    SMTPTimeoutError,
)
from aiosmtplib.protocol import LINE_ENDINGS_REGEX, SMTPProtocol
from sqlalchemy import Engine

from ..content.headerguard import DEFAULT_MAX_HEADER_BYTES
from ..content.headers import header_block
from ..mailaddr import needs_smtputf8
from ..store import blobstore
from ..store.blobio import PIECE_BYTES, StoredBlobError, lean_page_cache, read_blob_piece

# PIECE_BYTES (imported above): how much of a stored message is read at a time, and about how much
# of it is written at a time. It is the piece of every blob read and write the store makes.
#: How much of the body of a message in the blob store's form the relay reads at a time. Each piece
#: is read through a blob handle of its own (no read snapshot is held while the far end is slow),
#: and a handle walks the chain of overflow pages from the start of the blob to its piece: the cost
#: of a read grows with the square of the number of pieces. Measured at 45 MiB: 256 KiB
#: 1.6 s (what the relay's reader did before), 512 KiB 1.0 s, 1 MiB 0.38 s, 2 MiB 0.19 s, 4 MiB
#: 0.11 s. The relay's memory grows with the piece too, by about one of them: a piece is let go of
#: before the next is read. (Once two were alive, the one written and the one read, and
#: in about a pass of four a third that a finished ``to_thread`` future still held as its result:
#: Python's peak of a three-message pass was 2.1 MiB and up to 2.9 MiB, with the far end in the same
#: process; it is 1.6 MiB.) The tests hold it to an eighth of a 24 MiB message, 3 MiB with SQLite's:
#: 512 KiB reads faster than the relay did and fits.
RELAY_PIECE_BYTES = 512 * 1024
#: The longest header block that is streamed (the product's own limit on a header block). A message
#: whose block is longer, or has no blank line in that much, goes by the whole-message path.
HEAD_LIMIT = DEFAULT_MAX_HEADER_BYTES
#: How much a first look at the head of a stored message reads at a time (a header block is a few
#: KiB; a piece of 256 KiB would be a hundred times what it needs).
_HEAD_STEP = 16 * 1024

#: The end of dkimpy's header block, which ``rfc822_parse`` finds by splitting the message on
#: ``\r?\n``: the first empty line, that is a line end straight after a line end, or one at the very
#: start. (Not :func:`~pyexchangeserver.content.headers.header_block`, which looks for CRLF CRLF or
#: LF LF only and so misses a bare LF followed by a CRLF.)
BLANK_LINE = re.compile(rb"(?:\A|\n)\r?\n")


def signing_view(mime: bytes) -> bytes:
    """``mime`` as a DKIM signature has to see it: the header block as stored and the body as DATA
    will carry it, every line end a CRLF (aiosmtplib's own regex, the one :class:`LineEndings`
    applies in pieces). ``mime`` itself, uncopied, when its body is CRLF throughout, which is the
    message the relay stores in practice.

    dkimpy keeps a lone CR in the body it hashes, and aiosmtplib turns it into a CRLF on the wire,
    so a signature of the stored bytes did not verify at the far end (measured, with a lone CR in
    the body, at its end, and as the line end: tests/sending/test_relay_stream.py). Signed
    over this view it does. A bare LF changes nothing for dkimpy (it reads ``\\r?\\n``), so such a
    message has the signature it always had. A lone CR in the header block is left as stored,
    as it always was: that header is another message on the wire, whatever is signed. The whole-
    message signer and the streamed one (:class:`WireStream`) both follow this rule, so the
    signature of a message is the same whichever path carries it.
    """
    blank = BLANK_LINE.search(mime)
    end = len(mime) if blank is None else blank.end()
    if mime.count(b"\r", 0, end) != mime.count(b"\r\n", 0, end):
        return mime
    if mime.count(b"\n", end) == mime.count(b"\r", end) == mime.count(b"\r\n", end):
        return mime
    return mime[:end] + LINE_ENDINGS_REGEX.sub(b"\r\n", mime[end:])


class StoredMessageError(StoredBlobError):
    """The stored message is not the one whose length was read with its row (it was changed or
    emptied between two pieces)."""


class MessageSource(Protocol):
    """What :class:`StreamedMessage` reads: a message of ``length`` bytes, in pieces. ``size`` is
    how big a piece is asked to be; ``None`` leaves it to the source (what suits how it reads)."""

    @property
    def length(self) -> int: ...

    def pieces(self, size: int | None = None) -> Iterator[bytes]: ...


class Smtputf8Refused(SMTPResponseException):
    """The message needs SMTPUTF8 (RFC 6531: an address with a non-ASCII local part, or a header
    block with non-ASCII bytes) and the next hop does not offer it. There is no downgrade (RFC 6531
    section 3.2 leaves the message undeliverable), so this is a permanent 5xx verdict on the
    transaction, raised before MAIL: the relay fails the recipients and the sender gets a DSN that
    says why."""

    def __init__(self) -> None:
        super().__init__(
            550,
            "5.6.7 this message needs SMTPUTF8 (an internationalised address or header), which "
            "the receiving server does not offer; it cannot be sent without it (RFC 6531)",
        )


def utf8_headers(block: bytes) -> bool:
    """Whether a header block holds non-ASCII text that is UTF-8 (RFC 6532), which only SMTPUTF8
    can carry. A block with 8-bit bytes that are not UTF-8 (a legacy mailer's Latin-1 names) is
    not an internationalised header: it goes as it always did, with no extension."""
    if block.isascii():
        return False
    try:
        block.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return True


def header_has_8bit(source: MessageSource) -> bool:
    """Whether the header block of ``source`` holds UTF-8 text beyond ASCII (:func:`utf8_headers`).

    A source that has a ``header_block()`` is asked for it (:class:`StoredSource` holds the block
    with its row: no read). When that is None, the block is read from the pieces up to the blank
    line that ends it (the first piece, for any message the header guard let in). A source with no
    ``header_block`` at all is not read for this (a test's own source): its headers count as ASCII.
    Blocking: call it from a worker thread."""
    ask = getattr(source, "header_block", None)
    if ask is None:
        return False
    block = ask()
    if block is not None:
        return utf8_headers(block)
    pieces = source.pieces()
    buffer = b""
    try:
        for piece in pieces:
            buffer += piece
            blank = BLANK_LINE.search(buffer)
            if blank is not None:
                return utf8_headers(buffer[: blank.start()])
        return utf8_headers(buffer)
    finally:
        _close(pieces)


def mail_options_for(
    client: aiosmtplib.SMTP,
    sender: str,
    recipients: Sequence[str],
    *,
    header_8bit: bool,
    body_8bit: bool = False,
) -> list[str]:
    """The MAIL options that carry an internationalised envelope or header block (the caller has
    run EHLO): ``SMTPUTF8`` when an address has a non-ASCII local part or the header block has
    non-ASCII bytes, and then ``BODY=8BITMIME`` too when the far end offers it; ``BODY=8BITMIME``
    alone for a body with 8-bit data when offered. None of this for an ASCII-only message, which
    goes as it always did. Raises :class:`Smtputf8Refused` when SMTPUTF8 is needed and not offered.
    """
    options: list[str] = []
    utf8 = header_8bit or needs_smtputf8(sender, *recipients)
    if utf8:
        if not client.supports_extension("smtputf8"):
            raise Smtputf8Refused
        options.append("SMTPUTF8")
    if (utf8 or body_8bit) and client.supports_extension("8bitmime"):
        options.append("BODY=8BITMIME")
    return options


# --------------------------------------------------------------------------- #
# The stored message
# --------------------------------------------------------------------------- #


class BlobSource:
    """The ``column`` of the row ``row_id`` of ``table`` (the relay's ``mime_blob`` of an
    ``outbound_message``), read in pieces with ``sqlite3.Connection.blobopen`` on a connection of
    ``engine``.

    ``length`` is what the row's ``length()`` said when the relay found the message due; each piece
    is read through a blob handle of its own, opened and closed around that one read, and the
    handle's length must still be ``length``. The handle is what holds a read transaction, so no
    snapshot outlives a piece: a checkpoint can finish while the far end takes its time. The reads
    work from a worker thread (the connections are made with ``check_same_thread=False``). On an
    engine that is not SQLite's the first read fails, and the relay reads the message whole.
    """

    def __init__(
        self,
        engine: Engine,
        row_id: int,
        length: int,
        *,
        table: str = "outbound_message",
        column: str = "mime_blob",
    ) -> None:
        self._engine = engine
        self._row_id = row_id
        self._table = table
        self._column = column
        self.length = length
        self._head_block: bytes | None = None

    def header_block(self) -> bytes | None:
        """The header block :meth:`head` read, so that asking for it again is no second read of the
        message; None before :meth:`head` has found one (the block is then read from the pieces)."""
        return self._head_block

    def pieces(self, size: int | None = None) -> Generator[bytes]:
        """The stored message, ``size`` bytes at a time (the last piece is what is left;
        :data:`~pyexchangeserver.store.blobio.PIECE_BYTES` by default).

        The connection's page cache is cut for the length of the read and put back at its end
        (:func:`~pyexchangeserver.store.blobio.lean_page_cache`; an abandoned read gives its
        connection back in ``finally``).
        """
        size = PIECE_BYTES if size is None else size
        raw = self._engine.raw_connection()
        try:
            connection = raw.driver_connection
            assert connection is not None
            with lean_page_cache(connection):
                offset = 0
                while offset < self.length:
                    want = min(size, self.length - offset)
                    start, offset = offset, offset + want
                    yield self._read(connection, start, want)  # not kept here: one piece at a time
        finally:
            raw.close()

    def _read(self, connection: sqlite3.Connection, start: int, want: int) -> bytes:
        """``want`` bytes of the stored message from ``start``, through a blob handle that lives
        for this read only (:func:`~pyexchangeserver.store.blobio.read_blob_piece`, which the
        snapshot of a stored draft reads its blobs with too)."""
        try:
            return read_blob_piece(
                connection, self._table, self._column, self._row_id, self.length, start, want
            )
        except StoredBlobError as exc:
            raise StoredMessageError(str(exc)) from exc

    def head(self, limit: int = HEAD_LIMIT) -> bytes | None:
        """The message up to and including its first blank line (CRLF CRLF or LF LF, whichever
        comes first), or ``None`` when that is more than ``limit`` bytes (or the message has no
        blank line in so many): what the report of a failure attaches of it.

        :func:`~pyexchangeserver.content.headers.header_block` and
        :func:`~pyexchangeserver.content.mime.header_section` give the same answer for this head as
        for the whole message, so the report built from it is the one the whole message gives.
        """
        head = _head_of(self.pieces(_HEAD_STEP), limit)
        if head is not None:
            blank = BLANK_LINE.search(head)
            self._head_block = head if blank is None else head[: blank.start()]
        return head


class StoredSource:
    """A message in the blob store's form (``outbound_message.mime_head`` and ``body_id``), read in
    two parts: its header block, which the relay read with the row, and the pieces of its body.

    ``length`` is the header block and the body together, the message the row says it is. The body
    is read through :func:`~pyexchangeserver.store.blobstore.pieces`, a blob handle for each piece
    (so no read snapshot outlives a piece) on a connection of ``engine``; ``length`` of the body is
    checked at every piece, and a body that is not that long any more is
    :class:`StoredMessageError`. A message of the previous release's form is a
    :class:`BlobSource`, and the relay uses whichever the row is in.

    The header block is what the row holds, which is not always the message's own: it ends at the
    first blank line as dkimpy reads one, and a message whose block is longer than the store's cut
    has none (its whole self is the body). Whatever reads the message from its pieces reads the
    block from the bytes, as it did when the message was one blob.
    """

    def __init__(self, engine: Engine, head: bytes, body_id: int | None, body_length: int) -> None:
        self._engine = engine
        self._head = head
        self._body_id = body_id
        self._body_length = body_length
        self.length = len(head) + body_length

    def header_block(self) -> bytes | None:
        """The header block the row holds (no read), or None when the row has none (the block was
        longer than the store's cut: it is in the pieces)."""
        return self._head or None

    def pieces(self, size: int | None = None) -> Generator[bytes]:
        """The message: the header block as one piece, then its body ``size`` bytes at a time
        (:data:`RELAY_PIECE_BYTES` by default; the last piece is what is left)."""
        if self._head:
            yield self._head
        if self._body_length <= 0 or self._body_id is None:
            return
        body = blobstore.pieces(
            self._engine,
            self._body_id,
            self._body_length,
            RELAY_PIECE_BYTES if size is None else size,
        )
        try:
            yield from _checked(body)
        finally:
            body.close()

    def head(self, limit: int = HEAD_LIMIT) -> bytes | None:
        """The message up to and including its first blank line, as :meth:`BlobSource.head`."""
        return _head_of(self.pieces(_HEAD_STEP), limit)


def _checked(pieces: Iterator[bytes]) -> Iterator[bytes]:
    """``pieces`` with a stored blob that changed or went made a :class:`StoredMessageError`."""
    try:
        yield from pieces
    except StoredBlobError as exc:
        raise StoredMessageError(str(exc)) from exc


def _head_of(pieces: Generator[bytes], limit: int) -> bytes | None:
    """The start of a message read in ``pieces`` up to and including its first blank line (CRLF CRLF
    or LF LF), or ``None`` when that is more than ``limit`` bytes (or there is none in so many)."""
    buffer = bytearray()
    with contextlib.closing(pieces) as opened:
        for piece in opened:
            buffer += piece
            block, separator, _rest = header_block(bytes(buffer))
            if separator:
                head = block + separator
                return head if len(head) <= limit else None
            if len(buffer) > limit:
                return None
    return bytes(buffer) if len(buffer) <= limit else None


# --------------------------------------------------------------------------- #
# What goes on the wire
# --------------------------------------------------------------------------- #


class LineEndings:
    """aiosmtplib's ``LINE_ENDINGS_REGEX.sub(b"\\r\\n", message)`` for a message that arrives in
    pieces: every line end (CRLF, a lone LF, a lone CR) comes out as CRLF.

    A CR at the end of a piece waits for the next one, which may start with its LF; at the end of
    the message (:meth:`finish`) it was a lone CR, and is a line end. A piece that is CRLF
    throughout (what the relay stores, in practice) is passed on as it is, without a copy.
    """

    def __init__(self) -> None:
        self._held = False  # the last piece ended in a CR that has not been written yet

    def feed(self, piece: bytes) -> bytes:
        if self._held:
            piece = b"\r" + piece
            self._held = False
        if piece.endswith(b"\r"):
            self._held = True
            piece = piece[:-1]
        if not piece:
            return piece
        count = piece.count(b"\r")
        if count == piece.count(b"\n") == piece.count(b"\r\n"):
            return piece  # every CR has its LF and every LF its CR
        return LINE_ENDINGS_REGEX.sub(b"\r\n", piece)

    def finish(self) -> bytes:
        if self._held:
            self._held = False
            return b"\r\n"
        return b""


class WireEncoder:
    """What aiosmtplib's ``SMTPProtocol.execute_data_command`` writes after ``DATA`` for a message
    that arrives in pieces, byte for byte: the line ends made CRLF, a period at the start of a line
    doubled (across the boundary of two pieces too), a CRLF if the message does not end in one
    (an empty message is one blank line), and the closing line ``.\\r\\n``.

    ``feed`` each piece, write what it returns, and write what ``finish`` returns last.
    """

    def __init__(self) -> None:
        self._endings = LineEndings()
        self._at_line_start = True  # nothing written yet, or what was written ended in a line end
        self._written = False

    def feed(self, piece: bytes) -> bytes:
        out = self._endings.feed(piece)
        if not out:
            return out
        if self._at_line_start and out.startswith(b"."):
            out = b"." + out
        if b"\n." in out:
            out = out.replace(b"\n.", b"\n..")
        self._at_line_start = out.endswith(b"\n")
        self._written = True
        return out

    def finish(self) -> bytes:
        tail = self._endings.finish()  # a CR the message ended with: a line end, nothing after it
        if tail:
            self._written = self._at_line_start = True
        closing = b"" if self._written and self._at_line_start else b"\r\n"
        return tail + closing + b".\r\n"


# --------------------------------------------------------------------------- #
# What a DKIM signature covers
# --------------------------------------------------------------------------- #


class SimpleBodyHash:
    """The SHA-256 of a message body under the ``simple`` body canonicalization of RFC 6376, which
    is what ``dkim.sign`` hashes (``canonicalize=(b"relaxed", b"simple")``): every CRLF at the end
    of the body dropped and one put back, so that an empty body is one CRLF.

    ``update`` takes the body in pieces that are CRLF throughout (:class:`WireStream` makes them
    so); the CRLFs at the end of a piece are held back until more of the body follows them.
    """

    def __init__(self) -> None:
        self._hash = hashlib.sha256()
        self._blank_lines = 0  # CRLFs at the end of what has been seen, not yet hashed

    def update(self, piece: bytes) -> None:
        end = len(piece)
        while end >= 2 and piece.endswith(b"\r\n", 0, end):
            end -= 2
        held = (len(piece) - end) // 2
        if end == 0:  # blank lines only
            self._blank_lines += held
            return
        while self._blank_lines:  # more body follows them: they were inside it
            step = min(self._blank_lines, 32 * 1024)
            self._hash.update(b"\r\n" * step)
            self._blank_lines -= step
        self._hash.update(memoryview(piece)[:end])
        self._blank_lines = held

    def digest(self) -> bytes:
        done = self._hash.copy()
        done.update(b"\r\n")  # the one CRLF canonicalization keeps
        return done.digest()


class WireStream:
    """A stored message read for signing: its header block (``header_block``, as dkimpy parses
    it, through the first blank line) and the rest of it as the wire carries it (:meth:`body`).

    :meth:`read` makes one from the pieces of a message. The block is the raw bytes dkimpy would
    parse from the whole message, so the headers it finds, and the From domains and the header list
    the relay takes from it, are what the whole message gave. The body is made CRLF throughout,
    which dkimpy does not do for a lone CR: it keeps the CR in the body it hashes, and aiosmtplib
    turns it into a CRLF on the wire, so a message with a lone CR in its body failed verification
    at the far end. A signature over the body as the wire carries it verifies. (A lone CR in the
    header block is left to the whole-message path, which signs it as it always did.)
    """

    def __init__(self, header_block: bytes, rest: bytes, pieces: Iterator[bytes]) -> None:
        self.header_block = header_block
        self._rest = rest
        self._pieces = pieces

    @classmethod
    def read(cls, pieces: Iterable[bytes], limit: int = HEAD_LIMIT) -> WireStream | None:
        """The stream of ``pieces``, or ``None`` when it has to go by the whole-message path: the
        message is empty, its header block runs past ``limit`` bytes (or has no end in so many), or
        has a lone CR in it."""
        source = iter(pieces)
        buffer: bytes | bytearray = b""
        end: int | None = None
        try:
            for piece in source:
                scanned = max(0, len(buffer) - 3)
                if not buffer:
                    buffer = piece  # the usual head is inside the first piece: no copy of it
                else:
                    if isinstance(buffer, bytes):
                        buffer = bytearray(buffer)
                    buffer += piece
                found = BLANK_LINE.search(buffer, scanned)
                if found is not None:
                    end = found.end()
                    break
                if len(buffer) > limit:
                    _close(source)
                    return None
        except BaseException:
            _close(source)
            raise
        if end is None:
            end = len(buffer)  # the message ends inside its header block
        if not buffer or end > limit:
            _close(source)
            return None
        head = bytes(buffer[:end])
        if head.count(b"\r") != head.count(b"\r\n"):
            _close(source)
            return None
        return cls(head, bytes(buffer[end:]), source)

    def body(self) -> Iterator[bytes]:
        """The rest of the message, made CRLF throughout, in pieces. Once."""
        endings = LineEndings()
        out = endings.feed(self._rest)
        self._rest = b""
        if out:
            yield out
        for piece in self._pieces:
            out = endings.feed(piece)
            del piece  # one piece at a time: the next is read when this one has been used
            if out:
                yield out
                del out
        tail = endings.finish()
        if tail:
            yield tail

    def close(self) -> None:
        _close(self._pieces)


def _close(pieces: Iterator[bytes]) -> None:
    """Close a generator of pieces that is not read to its end, so that what it holds (a
    connection) is given back; it may be running on another thread, which is not an error here."""
    close = getattr(pieces, "close", None)
    if close is not None:
        with contextlib.suppress(ValueError):
            close()


# --------------------------------------------------------------------------- #
# The message a Sender is handed, and its DATA
# --------------------------------------------------------------------------- #


class StreamedMessage:
    """What a streaming Sender is handed in place of the ``bytes`` aiosmtplib's ``sendmail`` takes:
    ``signature`` (the DKIM-Signature header to put in front of the stored message, ``b""`` when
    it goes out unsigned) and the stored message itself, which is read in pieces as it is written.

    ``size`` is what ``sendmail`` would have measured to send as ``SIZE`` with MAIL: the length of
    the signed message before DATA changes its line ends and doubles its periods.
    """

    __slots__ = ("signature", "source")

    def __init__(self, signature: bytes, source: MessageSource) -> None:
        self.signature = signature
        self.source = source

    @property
    def size(self) -> int:
        return len(self.signature) + self.source.length

    def wire_pieces(self, size: int | None = None) -> Generator[bytes]:
        """What follows ``DATA``, in pieces: the signature, the stored message and the closing
        line, as :class:`WireEncoder` writes them. Each piece comes from a read (of ``size`` bytes,
        or of the size the source suits), and is meant to be produced on a worker thread."""
        encoder = WireEncoder()
        if self.signature:
            out = encoder.feed(self.signature)
            if out:
                yield out
        for piece in self.source.pieces() if size is None else self.source.pieces(size):
            out = encoder.feed(piece)
            del piece  # one piece at a time: this one is let go before the next is read
            if out:
                yield out
                del out  # the writer has had it: it is not held while the next is read
        yield encoder.finish()


async def send_streamed(
    client: aiosmtplib.SMTP,
    sender: str,
    recipients: Sequence[str],
    message: StreamedMessage,
) -> tuple[dict[str, SMTPResponse], str]:
    """``client.sendmail(sender, recipients, <the signed message>)`` for a :class:`StreamedMessage`:
    the same conversation, with the message written in pieces.

    This is ``SMTP.sendmail`` of aiosmtplib 5.1.2 with ``SMTP.data`` replaced by :func:`_data`:
    MAIL with ``size=`` when the server advertises SIZE (``message.size``, which is the length
    ``sendmail`` would have measured), a RCPT for each recipient with the refusals collected, and
    ``SMTPRecipientsRefused`` when every one was refused, DATA, and an RSET after any answer of the
    server's that fails the transaction. It returns what ``sendmail`` returns. (``sendmail`` also
    holds ``_sendmail_lock``; the client of a relay attempt is its own, with one conversation.)
    """
    mail_options: list[str] = []
    await client._ehlo_or_helo_if_needed()
    header_8bit = await asyncio.to_thread(header_has_8bit, message.source)
    extension = mail_options_for(client, sender, recipients, header_8bit=header_8bit)
    encoding = "utf-8" if "SMTPUTF8" in extension else "ascii"
    if client.supports_extension("size"):
        mail_options.insert(0, f"size={message.size}")
    mail_options.extend(extension)
    try:
        await client.mail(sender, options=mail_options, encoding=encoding)
        recipient_errors = await client._send_recipients(recipients, [], encoding=encoding)
        response = await _data(client, message)
    except (SMTPResponseException, SMTPRecipientsRefused):
        # disconnected on the reset, or a bad status: not what to raise
        with contextlib.suppress(ConnectionError, SMTPResponseException):
            await client.rset()
        raise
    return recipient_errors, response.message


async def _data(client: aiosmtplib.SMTP, message: StreamedMessage) -> SMTPResponse:
    """``SMTP.data`` for a :class:`StreamedMessage`. It closes the connection on anything but an
    answer of the server's: ``data`` does for a lost connection and a timeout, and here the message
    is read after DATA has begun, so a message that cannot be read to its end is one more reason
    (the far end drops a message that has no closing line, and a QUIT must not follow half of one:
    it would be a line of the message)."""
    protocol = client.protocol
    if protocol is None:
        raise SMTPServerDisconnected("Connection lost")
    await client._ehlo_or_helo_if_needed()
    try:
        return await _execute_data_command(protocol, message, client.timeout)
    except SMTPResponseException:
        raise
    except BaseException:
        client.close()
        raise


async def _execute_data_command(
    protocol: SMTPProtocol, message: StreamedMessage, timeout: float | None
) -> SMTPResponse:
    """``SMTPProtocol.execute_data_command`` with the message written in pieces: DATA, the server's
    go-ahead, the pieces, and the server's answer, in the one holding of the command lock."""
    if protocol._command_lock is None:
        raise SMTPServerDisconnected("Server not connected")
    async with protocol._command_lock:
        protocol.write(b"DATA\r\n")
        start_response = await protocol.read_response(timeout=timeout)
        if start_response.code != SMTPStatus.start_input:
            raise SMTPDataError(start_response.code, start_response.message)
        await _write_message(protocol, message, timeout)
        response = await protocol.read_response(timeout=timeout)
        if response.code != SMTPStatus.completed:
            raise SMTPDataError(response.code, response.message)
    return response


def _next_piece(pieces: Iterator[bytes], handed: list[bytes | None]) -> None:
    """Read the next piece on a worker thread and leave it in ``handed`` (nothing if the message is
    over). It is not the result of the call: the finished futures of ``asyncio.to_thread`` keep
    their result until they are collected, and a piece of 512 KiB kept for that long was held
    beside the one being read and the one being written (measured: a third piece, in one pass of
    four)."""
    handed[:] = [next(pieces, None)]


async def _write_message(
    protocol: SMTPProtocol, message: StreamedMessage, timeout: float | None
) -> None:
    """Write the message piece by piece, waiting after each for the transport to take it (so that a
    slow far end holds the message back in the database and not in memory).

    A far end that takes nothing for ``timeout`` seconds ends it with ``SMTPTimeoutError``, which
    the one-write path had as the wait for the reply (that wait began after the whole message was
    handed to the transport). A connection that goes ends the writing quietly: what the server
    said before it went (a 552 at the size, say) is waiting for ``read_response``, which returns it
    or raises the disconnect, as it does when the message was written at once.
    """
    pieces = message.wire_pieces()
    handed: list[bytes | None] = []
    try:
        while True:
            await asyncio.to_thread(_next_piece, pieces, handed)
            piece = handed.pop()
            if piece is None:
                return
            try:
                protocol.write(piece)
                try:
                    await asyncio.wait_for(protocol._drain_helper(), timeout)
                except TimeoutError as exc:
                    raise SMTPTimeoutError("Timed out sending the message to the server") from exc
            except SMTPTimeoutError:
                raise
            except (SMTPServerDisconnected, ConnectionError):
                return
            del piece  # the transport has it (or has sent it): the next is read beside nothing
    finally:
        _close(pieces)
