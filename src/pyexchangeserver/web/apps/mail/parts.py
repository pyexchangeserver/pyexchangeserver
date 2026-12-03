"""Mail: signed part URLs for ``cid:`` images.

The message body is shown in a sandboxed frame without ``allow-same-origin``: its sub-requests
carry no cookies, so an inline image cannot be fetched with the session. Each ``cid:`` reference is
rewritten to ``/mail/part/<token>``. The token is an HMAC-SHA256 under a process-random key over the
mailbox id, the message id, the attachment number and an expiry (10 minutes); it is the only
credential the request carries, compared in constant time. A bad, expired or foreign token is a
plain ``404``.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass

from ...core.textinput import parse_uint

TOKEN_LIFETIME_SECONDS = 600


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _unb64(text: str) -> bytes | None:
    try:
        return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    except (binascii.Error, ValueError):
        return None


@dataclass(frozen=True, slots=True)
class Part:
    mailbox_id: int
    mid: int
    number: int


class PartSigner:
    """Signs and verifies part tokens. One per web app (the key lives as long as the process)."""

    def __init__(
        self,
        key: bytes | None = None,
        *,
        lifetime: int = TOKEN_LIFETIME_SECONDS,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._key = key or secrets.token_bytes(32)
        self._lifetime = lifetime
        self._clock = clock

    def _mac(self, payload: bytes) -> bytes:
        return hmac.new(self._key, payload, hashlib.sha256).digest()

    def sign(self, mailbox_id: int, mid: int, number: int) -> str:
        expires = int(self._clock()) + self._lifetime
        payload = f"{mailbox_id}.{mid}.{number}.{expires}".encode("ascii")
        return f"{_b64(payload)}.{_b64(self._mac(payload))}"

    def verify(self, token: str) -> Part | None:
        """The part a valid, unexpired token names; ``None`` for anything else."""
        encoded, dot, mac_text = token.partition(".")
        if not dot or len(token) > 200:
            return None
        payload = _unb64(encoded)
        mac = _unb64(mac_text)
        if payload is None or mac is None:
            return None
        if not hmac.compare_digest(mac, self._mac(payload)):
            return None
        fields = payload.decode("ascii", "replace").split(".")
        if len(fields) != 4:
            return None
        mailbox_id, mid, number, expires = (parse_uint(f) for f in fields)
        if mailbox_id is None or mid is None or number is None or expires is None:
            return None
        if int(self._clock()) > expires:
            return None
        return Part(mailbox_id, mid, number)
