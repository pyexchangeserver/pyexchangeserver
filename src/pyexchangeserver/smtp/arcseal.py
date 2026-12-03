"""An ARC set made over pieces: the redirect's seal without a parse of the whole message (the mirror
image of :mod:`~pyexchangeserver.smtp.instream`, which verifies).

``dkim.arc_sign(message)`` reads the whole message into ``rfc822_parse`` before it looks at a
header: ``re.split`` makes a list of every line (1.5 x the message for the base64 lines of a phone's
photos) and the body is joined again (1.0 x), 3.64 x the message at once, and a
rule redirect of a message of megabytes peaked at 8.4 x in that call. Everything ``ARC.sign`` does
with the message but one thing it does with the header block: the Authentication-Results it reads
the verdict from, the instance and the chain it continues, the ARC-Authentication-Results, the
headers the ARC-Message-Signature covers, and the ARC-Seal over the ARC headers. The one thing it
does with the body is the body hash of the ARC-Message-Signature (``bh=``).

Here dkimpy's own ``ARC.sign`` runs, unchanged, on the header part of the message (the message up
to its first blank line, which is where ``rfc822_parse`` stops reading headers), and the body hash
it would have made is made here instead, over the body in pieces (:class:`~.instream.BodyHash`,
relaxed, which is the ``c=relaxed/relaxed`` ``ARC.sign`` signs with), and handed to dkimpy's own
``gen_header`` as the ``bh=`` of the ARC-Message-Signature (:meth:`_SealingARC.gen_header`). The
hash is taken only when ``sign`` has got as far as the ARC-Message-Signature, as dkimpy's own is:
a message with no Authentication-Results of ours, a chain that cannot be continued or a key that
cannot be read is left unread past its header block.

What is copied from dkimpy 1.1.8 is the four lines of ``arc_sign`` that make the ``ARC`` and call
``sign`` (:func:`arc_set`). Nothing of ``ARC.sign``, ``gen_header`` or the canonicalizations is
copied; so dkimpy is pinned exactly (pyproject.toml;
``tests/sending/test_lean_forwards.py`` fails when the installed version, or the source of
what this relies on, differs).

**A lone CR in the body** is a CRLF on the wire (aiosmtplib makes every line end of DATA a CRLF)
where dkimpy keeps it in the body it hashes, so a seal of the stored bytes did not verify at the far
end: the same thing the relay's DKIM signature met (:func:`~pyexchangeserver.smtp.outstream.
signing_view`). The body is hashed as the wire carries it, by the same rule: every line end a CRLF,
unless the header block holds a lone CR itself (then the message is left as stored, as
``signing_view`` leaves it). The message that is sealed keeps its bytes.
"""

from __future__ import annotations

import base64
from collections.abc import Callable, Sequence
from typing import Any

import dkim

from .instream import PIECE_BYTES, BodyHash
from .outstream import LineEndings


class _SealingARC(dkim.ARC):
    """dkimpy's ``ARC`` over the header part of a message, with the message's body to be hashed in
    pieces when ``sign`` asks the ``gen_header`` for the ARC-Message-Signature."""

    def __init__(self, header: bytes, body: Sequence[memoryview]) -> None:
        # the options ``dkim.arc_sign`` makes its ARC with
        super().__init__(header, logger=None, signature_algorithm=b"rsa-sha256", linesep=b"\r\n")
        self._body = body
        # a lone CR in the header block: the message is signed as it is stored (``signing_view``)
        self._wire = header.count(b"\r") == header.count(b"\r\n")
        self._body_hash: bytes | None = None

    def body_hash(self) -> bytes:
        """The base64 of the SHA-256 ``ARC.sign`` makes of the relaxed body, as ``bh=``."""
        if self._body_hash is None:
            hasher: Callable[[], Any] = dkim.HASH_ALGORITHMS[self.signature_algorithm]
            body = BodyHash(hasher, relaxed=True)
            endings = LineEndings() if self._wire else None
            for segment in self._body:
                for start in range(0, len(segment), PIECE_BYTES):
                    piece: bytes | memoryview = segment[start : start + PIECE_BYTES]
                    if endings is not None:
                        piece = endings.feed(bytes(piece))
                    body.update(piece)
            if endings is not None:
                body.update(endings.finish())
            self._body_hash = base64.b64encode(body.digest())
        return self._body_hash

    def gen_header(
        self,
        fields: list[tuple[bytes, bytes]],
        include_headers: Any,
        canon_policy: Any,
        header_name: bytes,
        pk: Any,
        standardize: bool = False,
    ) -> bytes:
        """dkimpy's ``gen_header``, given the real ``bh=`` where ``sign`` has put the hash of the
        empty body it read (the header part has no body) into the ARC-Message-Signature's fields."""
        if header_name == b"ARC-Message-Signature":
            fields = [
                (name, self.body_hash() if name == b"bh" else value) for name, value in fields
            ]
        result: bytes = super().gen_header(
            fields, include_headers, canon_policy, header_name, pk, standardize
        )
        return result


def arc_set(
    header: bytes,
    body: Sequence[memoryview],
    *,
    selector: bytes,
    domain: bytes,
    private_key: bytes,
    srv_id: bytes,
) -> list[bytes]:
    """``dkim.arc_sign(message, selector, domain, private_key, srv_id)`` for a message given as its
    header part and its body in pieces (:func:`~pyexchangeserver.smtp.instream.dkim_view`): the
    ARC set of header lines to put in front of the message, ``[]`` where dkimpy makes none, the same
    exceptions where it raises. The clock is dkimpy's (``t=``).

    The body is as the wire carries it: see the module docstring.
    """
    # (dkimpy 1.1.8's ``arc_sign``, with its ``ARC`` replaced by :class:`_SealingARC`)
    a = _SealingARC(header, body)
    include_headers = a.default_sign_headers()
    arc_headers: list[bytes] = a.sign(
        selector,
        domain,
        private_key,
        srv_id,
        include_headers=include_headers,
        timestamp=None,
        standardize=False,
    )
    return arc_headers
