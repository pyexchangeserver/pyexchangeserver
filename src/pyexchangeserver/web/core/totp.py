"""Time-based one-time codes (RFC 6238) and the other secrets of two-step sign-in.

HMAC-SHA1, 30-second steps, six digits: what every authenticator app (Apple Passwords, Google
Authenticator, 1Password ...) speaks by default. Standard library only, plus ``segno`` for the QR
code. :func:`match_step` accepts the step before and after the current one (clocks drift) and
compares the typed code with every candidate using ``hmac.compare_digest``, never leaving early.

Recovery codes are 16 characters of the RFC 4648 base32 alphabet (80 bits) shown in groups of
four; only their SHA-256 is stored (they have far too much entropy to need a slow hash).
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import secrets
import struct
from datetime import datetime
from urllib.parse import quote

import segno

STEP_SECONDS = 30
DIGITS = 6
#: Steps either side of the current one that are still accepted.
WINDOW = 1
#: Bytes of a new secret (RFC 4226 recommends 160 bits).
SECRET_BYTES = 20

RECOVERY_CODE_COUNT = 10
RECOVERY_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567"
RECOVERY_LENGTH = 16
RECOVERY_GROUP = 4


def new_secret() -> str:
    """A fresh shared secret, base32 (what the QR code and the "enter manually" text carry)."""
    return base64.b32encode(secrets.token_bytes(SECRET_BYTES)).decode("ascii")


def is_valid_secret(secret: str) -> bool:
    """True for base32 text of a whole number of 5-byte groups that decodes to 16-64 bytes."""
    try:
        raw = base64.b32decode(secret, casefold=False)
    except (binascii.Error, ValueError):
        return False
    return 16 <= len(raw) <= 64 and base64.b32encode(raw).decode("ascii") == secret


def _key(secret: str) -> bytes:
    bare = secret.replace(" ", "").upper()
    return base64.b32decode(bare + "=" * (-len(bare) % 8))


def code_for_step(secret: str, step: int, *, digits: int = DIGITS) -> str:
    """The code of one step (RFC 4226 HOTP with the step as the counter)."""
    digest = hmac.new(_key(secret), struct.pack(">Q", step), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    value = struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF
    return str(value % 10**digits).zfill(digits)


def step_at(moment: datetime) -> int:
    """The step number of a point in time (``floor(unix time / 30)``)."""
    return int(moment.timestamp()) // STEP_SECONDS


def normalise_code(typed: str) -> str:
    """A typed code without the spaces and dashes people (and apps) put in it."""
    return "".join(typed.split()).replace("-", "")


def looks_like_totp_code(typed: str) -> bool:
    cleaned = normalise_code(typed)
    return len(cleaned) == DIGITS and cleaned.isascii() and cleaned.isdigit()


def match_step(secret: str, typed: str, moment: datetime, *, window: int = WINDOW) -> int | None:
    """The step ``typed`` is the code of (within ``window`` steps of ``moment``), else ``None``.

    Every candidate step is computed and compared, whether or not an earlier one matched, so the
    time taken does not say which step (or whether any) matched.
    """
    cleaned = normalise_code(typed).encode("ascii", "replace")
    current = step_at(moment)
    matched: int | None = None
    for step in range(current - window, current + window + 1):
        expected = code_for_step(secret, step).encode("ascii")
        if hmac.compare_digest(expected, cleaned):
            matched = step
    return matched


def provisioning_uri(secret: str, account: str, issuer: str) -> str:
    """The ``otpauth://`` link authenticator apps read from the QR code."""
    label = f"{quote(issuer, safe='')}:{quote(account, safe='')}"
    return (
        f"otpauth://totp/{label}?secret={secret}&issuer={quote(issuer, safe='')}"
        f"&algorithm=SHA1&digits={DIGITS}&period={STEP_SECONDS}"
    )


def qr_svg(uri: str) -> str:
    """The QR code of ``uri`` as inline ``<svg>`` markup with no ``style`` attribute or element
    (the page's CSP forbids them; segno colours with ``fill`` / ``stroke`` attributes)."""
    svg = segno.make(uri, error="m").svg_inline(scale=5, border=3, dark="#000000", light="#ffffff")
    if "style" in svg.lower():
        raise ValueError("the QR code SVG carries a style")
    return svg


def group_secret(secret: str) -> str:
    """The secret in groups of four for reading aloud or typing: ``ABCD EFGH ...``."""
    return " ".join(secret[i : i + 4] for i in range(0, len(secret), 4))


# ---- recovery codes -------------------------------------------------------------------------


def new_recovery_code() -> str:
    """One recovery code, grouped for display: ``ABCD-EFGH-IJKL-MNOP`` (80 bits)."""
    raw = "".join(secrets.choice(RECOVERY_ALPHABET) for _ in range(RECOVERY_LENGTH))
    return "-".join(raw[i : i + RECOVERY_GROUP] for i in range(0, RECOVERY_LENGTH, RECOVERY_GROUP))


def recovery_hash(typed: str) -> str:
    """The SHA-256 (hex) a recovery code is stored as; case, spaces and dashes do not matter."""
    return hashlib.sha256(normalise_code(typed).upper().encode("utf-8", "replace")).hexdigest()
