"""A received message verified in pieces: DKIM and ARC over a body that is never copied (the mirror
image of :mod:`~pyexchangeserver.smtp.outstream`).

``dkim.DKIM(message)`` and ``dkim.arc_verify(message)`` read the whole message into
``rfc822_parse`` before they look at a signature: ``re.split`` makes a list of every line (1.5 x the
message for the base64 lines of a phone's photos) and the body is joined again (1.0 x), 3.64 x the
message in all, once for the DKIM check and once more for ARC. Each signature
then canonicalizes the body (relaxed: three regex passes, a new copy each) before it hashes it.

Here dkimpy reads the header block alone, the message up to its first blank line, which is where
``rfc822_parse`` stops reading headers. It does with that what it always did: finds the signatures,
asks ``dnsfunc`` for the key, hashes the headers and checks the signature. The one thing it does
with the body, the body hash of ``DomainSigner.verify_sig_process``, is made here, over the body in
pieces of :data:`PIECE_BYTES` (:class:`BodyHash`), and handed back to dkimpy's own code as "the
body hash matched". That is the whole of what is copied from dkimpy 1.1.8 (the first half of
``verify_sig_process``, in :meth:`_PieceVerifier._check_body_hash`), so dkimpy is pinned exactly
(pyproject.toml; ``tests/sending/test_inbound_one_copy.py`` fails when the installed version, or the
source of the pieces this mirrors, differs).

The results are dkimpy's: the same verdict for every signature, the same exception at the same
point, the same ``dnsfunc`` calls in the same order (the key is looked up before the body is read,
as before). What differs is the cost, for relaxed canonicalization too: dkimpy's ``[\\t ]+\\r\\n``
regex is quadratic in a run of spaces that no line end follows (a body of a megabyte of spaces
holds a worker for hours), and the whitespace handling here is linear.
"""

from __future__ import annotations

import base64
import re
from collections.abc import Callable, Sequence
from typing import Any

import dkim

from .outstream import BLANK_LINE

#: How much of a body is canonicalized and hashed at a time.
PIECE_BYTES = 64 * 1024

#: dkimpy turns every line end of the body into CRLF (``rfc822_parse`` splits on ``\r?\n`` and
#: joins with ``\r\n``) and keeps a lone CR. A LF that no CR comes before is the only line end that
#: changes.
_BARE_LF = re.compile(rb"(?<!\r)\n")
#: One run of the whitespace relaxed canonicalization folds: ``[\t ]+``.
_WHITESPACE = re.compile(rb"[\t ]+")
#: The most CRLFs written to the hash at a time when a long run of blank lines turns out to be
#: inside the body (the run itself is only counted).
_BLANK_STEP = 32 * 1024


def dkim_view(first: bytes, rest: bytes | memoryview = b"") -> tuple[bytes, list[memoryview]]:
    """The message ``first + rest`` the way dkimpy reads it: ``(header part, body segments)``.

    The header part is the message through its first empty line (a line end straight after a line
    end, or one at the very start: :data:`~pyexchangeserver.smtp.outstream.BLANK_LINE`), exactly
    what ``rfc822_parse`` reads its headers from, so ``dkim.DKIM(header part)`` has the headers the
    whole message has. The body is what follows, as views (no copy) of ``first`` and ``rest``, in
    order. ``first`` holds the end of the header block whenever ``rest`` is not empty
    (:class:`~pyexchangeserver.smtp.inbound.SplitMessage` keeps it so); a message that has no empty
    line has no body.
    """
    blank = BLANK_LINE.search(first)
    if blank is None and len(rest):
        # (not reachable from a SplitMessage) the blank line is not in the part that should hold it
        first = b"".join([first, rest])
        rest = b""
        blank = BLANK_LINE.search(first)
    if blank is None:
        return first, []
    end = blank.end()
    return first[:end], [memoryview(first)[end:], memoryview(rest)]


def _blank_lines_ending(data: bytes) -> int:
    """How many CRLFs end ``data`` (pairs, counted from the end: ``\\r\\r\\n`` ends in one)."""
    if not data.endswith(b"\r\n"):
        return 0
    end = len(data.rstrip(b"\r\n"))
    run = len(data) - end
    if data.count(b"\r\n", end) * 2 == run:
        return run // 2  # the usual run: nothing but CRLFs
    pairs = 0
    at = len(data)
    while at >= 2 and data[at - 2] == 13 and data[at - 1] == 10:
        at -= 2
        pairs += 1
    return pairs


class BodyHash:
    """What dkimpy hashes of a body for one signature, taken over the body in pieces.

    dkimpy hashes ``canonicalize_body(body)[:l]``, where ``body`` is what ``rfc822_parse`` makes of
    the part after the header block (every line end a CRLF, a lone CR kept) and the canonicalization
    is the ``c=`` body half: ``simple`` (every CRLF at the end dropped and one put back, so that an
    empty body is one CRLF) or ``relaxed`` (the whitespace at the end of each line dropped, every
    other run folded to one space, then as ``simple``, except that a body that is nothing but line
    ends is empty). :meth:`update` takes the body in pieces cut anywhere, and :meth:`digest` is the
    hash dkimpy makes of the whole.

    What waits between two pieces is a flag each, not bytes: a CR (its LF may open the next piece)
    and, for relaxed, a run of whitespace (what it is followed by decides whether it is dropped or
    stands for one space, and the run itself is only ever one space or nothing). So a body of
    megabytes costs the piece in hand, and a run of blank lines is a count.
    """

    def __init__(
        self, hasher: Callable[[], Any], *, relaxed: bool, limit: int | None = None
    ) -> None:
        self._hash = hasher()
        self._relaxed = relaxed
        #: ``l=``: how many bytes of the canonicalized body count (None: all of them).
        self._room = limit
        self._cr = False  # the last piece ended in a CR that has not been read yet
        self._space = False  # relaxed: it ended in whitespace that has not been read yet
        self._blank = 0  # CRLFs at the end of what has been read: held until more follows them
        self._content = False  # something other than line ends has been read
        self._done = False

    @property
    def full(self) -> bool:
        """The ``l=`` bytes have been hashed: the rest of the body cannot change the digest."""
        return self._room is not None and self._room <= 0

    def update(self, piece: bytes | memoryview) -> None:
        if not len(piece) or self.full:
            return
        data = bytes(piece)
        pending = (b" " if self._space else b"") + (b"\r" if self._cr else b"")
        if pending:
            data = pending + data
        # A CR at the end may be the first half of a CRLF, and whitespace at the end of a line may
        # be dropped: what follows says. Neither is read until it does.
        self._cr = data.endswith(b"\r")
        if self._cr:
            data = data[:-1]
        self._space = False
        if self._relaxed:
            held = data.rstrip(b" \t")
            self._space = len(held) != len(data)
            data = held
        self._read(data)

    def _read(self, data: bytes) -> None:
        """``data``, which ends where nothing is waiting, through the canonicalization."""
        if not data:
            return
        data = _BARE_LF.sub(b"\r\n", data)
        if self._relaxed:
            data = _WHITESPACE.sub(b" ", data).replace(b" \r\n", b"\r\n")
        blank = _blank_lines_ending(data)
        end = len(data) - 2 * blank
        if end == 0:  # nothing but line ends: not part of the body until something follows them
            self._blank += blank
            return
        self._flush_blank()
        self._put(memoryview(data)[:end])
        self._blank = blank
        self._content = True

    def _flush_blank(self) -> None:
        while self._blank and not self.full:
            step = min(self._blank, _BLANK_STEP)
            self._put(b"\r\n" * step)
            self._blank -= step
        self._blank = 0

    def _put(self, data: bytes | memoryview) -> None:
        if self._room is not None:
            if self._room <= 0:
                return
            data = data[: self._room]
            self._room -= len(data)
        self._hash.update(data)

    def digest(self) -> bytes:
        """The hash of the whole body. Once: the body has ended."""
        if not self._done:
            self._done = True
            pending = (b" " if self._space else b"") + (b"\r" if self._cr else b"")
            self._cr = self._space = False
            if pending and not self.full:
                self._read(pending)
            if not self._relaxed or self._content:
                # the one CRLF the canonicalization puts back (an empty relaxed body has none)
                self._put(b"\r\n")
        return self._hash.digest()


class _PieceVerifier:
    """Mixed into dkimpy's ``DKIM`` and ``ARC`` (first, so that its method is the one called): they
    are given the header part of the message and the body as ``segments``, and take the body hash of
    each signature over the body in pieces (:class:`BodyHash`).

    Everything else is dkimpy's: ``verify_sig`` looks the key up (first, as it always did) and
    then calls ``verify_sig_process``; this does the body hash, and hands the signature on to
    dkimpy's own ``verify_sig_process`` without its ``bh=`` (the one thing in it that reads
    ``self.body``), for the header hash and the signature check.
    """

    # (set by the subclasses)
    _segments: Sequence[memoryview]
    _digests: dict[tuple[bytes, Callable[[], Any], int | None], bytes]
    # (dkimpy's)
    tlsrpt: Any
    seqtlsrpt: bool
    logger: Any

    def verify_sig_process(
        self, sig: dict[bytes, bytes], include_headers: Any, sig_header: Any, dnsfunc: Any
    ) -> Any:
        if b"bh" in sig:
            self._check_body_hash(sig)
            # (a copy: ``sig`` is also ``signature_fields``, which the caller may read)
            sig = {name: value for name, value in sig.items() if name != b"bh"}
        parent: Any = super()
        return parent.verify_sig_process(sig, include_headers, sig_header, dnsfunc)

    def _check_body_hash(self, sig: dict[bytes, bytes]) -> None:
        """dkimpy 1.1.8's ``DomainSigner.verify_sig_process`` down to the end of its body hash: the
        checks before it, the ``c=`` and ``l=`` and ``a=`` it reads, the hash, and the comparison,
        in dkimpy's order, raising what dkimpy raises."""
        if self.tlsrpt == "strict" and not self.seqtlsrpt:
            raise dkim.ValidationError("Message is tlsrpt and Service Type is not tlsrpt")
        if not self.tlsrpt and self.seqtlsrpt:
            raise dkim.ValidationError("Message is not tlsrpt and Service Type is tlsrpt")
        try:
            canon_policy = dkim.CanonicalizationPolicy.from_c_value(sig.get(b"c", b"simple/simple"))
        except dkim.InvalidCanonicalizationPolicyError as exc:
            raise dkim.MessageFormatError(f"invalid c= value: {exc.args[0]}") from exc
        hasher = dkim.HASH_ALGORITHMS[sig[b"a"]]
        limit = int(sig[b"l"]) if b"l" in sig and not self.tlsrpt else None
        body_hash = self._body_digest(canon_policy.body_algorithm.name == b"relaxed", hasher, limit)
        self.logger.debug(f"bh: {base64.b64encode(body_hash)}")
        try:
            expected = base64.b64decode(re.sub(rb"\s+", b"", sig[b"bh"]))
        except TypeError as exc:
            raise dkim.MessageFormatError(str(exc)) from exc
        if body_hash != expected:
            raise dkim.ValidationError(
                f"body hash mismatch (got {base64.b64encode(body_hash)!r}, expected {sig[b'bh']!r})"
            )

    def _body_digest(self, relaxed: bool, hasher: Callable[[], Any], limit: int | None) -> bytes:
        """The hash of the body under one canonicalization, hash function and length. A chain of
        ARC sets that were all signed one way asks the same question once for each set, and the
        body does not change between them: it is read once."""
        key = (b"relaxed" if relaxed else b"simple", hasher, limit)
        found = self._digests.get(key)
        if found is None:
            body = BodyHash(hasher, relaxed=relaxed, limit=limit)
            for segment in self._segments:
                for start in range(0, len(segment), PIECE_BYTES):
                    body.update(segment[start : start + PIECE_BYTES])
                    if body.full:
                        break
            found = self._digests[key] = body.digest()
        return found


class PieceDKIM(_PieceVerifier, dkim.DKIM):
    """``dkim.DKIM`` for a message given as its header part and its body in pieces: ``verify``
    gives what ``dkim.DKIM(message).verify`` gives."""

    def __init__(self, header: bytes, segments: Sequence[memoryview], **options: Any) -> None:
        super().__init__(header, **options)
        self._segments = segments
        self._digests = {}


class PieceARC(_PieceVerifier, dkim.ARC):
    """``dkim.ARC`` for a message given as its header part and its body in pieces."""

    def __init__(self, header: bytes, segments: Sequence[memoryview], **options: Any) -> None:
        super().__init__(header, **options)
        self._segments = segments
        self._digests = {}


def arc_verify(
    header: bytes, segments: Sequence[memoryview], *, dnsfunc: Callable[..., bytes | None]
) -> tuple[Any, list[dict[str, Any]], str]:
    """``dkim.arc_verify(message, dnsfunc=dnsfunc)`` for a message given as its header part and its
    body in pieces (dkimpy 1.1.8's own function, with its ``ARC`` replaced by :class:`PieceARC`)."""
    chain = PieceARC(header, segments, logger=None, minkey=1024, timeout=5)
    try:
        return chain.verify(dnsfunc=dnsfunc)
    except dkim.DKIMException as exc:
        return dkim.CV_Fail, [], f"{exc}"
