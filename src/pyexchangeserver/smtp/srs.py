"""Sender Rewriting Scheme (SRS) codec — pure, stdlib-only.

Implements the ``SRS0`` scheme of libsrs2 used to rewrite an envelope
sender when this server forwards a message on behalf of a mailbox, so the
forwarded copy's bounce path leads back here (never straight to the original
sender, which would fail SPF at the next hop and either bounce or get
junked). The wire local-part is::

    SRS0=HHHHHHHH=TT=origdomain=origlocal

- ``HHHHHHHH`` — an 8-char MAC (48 bits): the first 8 chars of
  ``base64(HMAC-SHA1(secret, (TT@origdomain@origlocal).lower()))``. The fields
  are joined with ``@`` so the MAC also covers where the domain ends and the
  local part begins; libsrs2 runs them together, which lets the holder of one
  valid address move that boundary ('bcd.example' + 'x' is 'bcd.exampl' + 'ex')
  without guessing anything. libsrs2 lowercases the hashed
  *input* only; the MAC keeps whatever case base64 produces and is compared
  verbatim (:func:`hmac.compare_digest`, constant-time). libsrs2's own MAC is
  4 chars (24 bits), few enough to guess online: the addresses
  minted that way are still decoded until :data:`LEGACY_MAC_UNTIL`, and are
  never minted again.
- ``TT`` — 2 base32 chars (RFC 4648 alphabet) encoding ``unixdays mod 1024``,
  i.e. roughly a 2.8-year-wrapping day counter.
- ``origdomain`` / ``origlocal`` — the original envelope sender split on the
  LAST ``@``. Domain is placed before local in the wire format specifically
  so an ``origlocal`` containing ``=`` (a nested/foreign SRS address, a
  plus-tag, ...) survives a bounded left-to-right split on decode.

This module is pure and DNS-free: no I/O, no imports beyond the stdlib. It is
the codec only — callers own the "is this our domain / is SRS on" policy.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import time
from datetime import UTC, datetime

# RFC 4648 base32 alphabet (5 bits/char); 2 chars = 10 bits = 0..1023, which
# is exactly the TT modulus.
_BASE32_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567"

# TT validity window, in days either side of "now" (libsrs2's default
# MAX_AGE is 21 days). A TT is also accepted if it decodes to "tomorrow"
# (age == 1023 mod 1024, i.e. -1) to absorb ordinary clock skew between the
# minting and validating hosts; anything else is rejected as expired.
_MAX_AGE_DAYS = 21
_DAY_MODULUS = 1024

#: Length of the MAC field, in base64 characters (6 bits each): 8 are 48 bits. The audit asked for
#: at least 40 bits so that guessing one online is out of reach.
MAC_LENGTH = 8

#: Length of the MAC field in the form libsrs2 uses and this server minted until the MAC was
#: lengthened: 4 characters, 24 bits, over the fields run together. Decoded until
#: :data:`LEGACY_MAC_UNTIL`.
LEGACY_MAC_LENGTH = 4

#: The 4-char form is decoded before this instant and refused from it on. Every address of that
#: form was minted before that change was deployed, so each runs out of its own 21 days by the
#: deploy plus 21 days; after that only a guess can still carry the form. This is that date, so the
#: bounces of recent forwards keep arriving until then (the change was deployed around
#: 2026-10-24/25). Move it if the deploy slips.
LEGACY_MAC_UNTIL = datetime(2026, 11, 16, tzinfo=UTC)


class SrsError(ValueError):
    """Base class for every SRS decode failure. NEVER include the secret."""


class SrsMalformed(SrsError):  # noqa: N818 - libsrs2/spec-mandated exact name, not *Error
    """Not a well-formed SRS0 local-part — treat as "not ours" (550 5.1.1)."""


class SrsBadHash(SrsError):  # noqa: N818 - libsrs2/spec-mandated exact name, not *Error
    """HMAC mismatch — a forged or tampered bounce (550 5.7.0)."""


class SrsExpired(SrsError):  # noqa: N818 - libsrs2/spec-mandated exact name, not *Error
    """Timestamp outside the validity window — a stale bounce (550 5.7.0)."""


def is_srs(localpart: str) -> bool:
    """Cheap, case-insensitive ``SRS0=`` prefix test (an RCPT-time gate)."""
    return localpart.lower().startswith("srs0=")


def _timestamp(unixdays: int) -> str:
    """Encode ``unixdays mod 1024`` as 2 base32 chars (5 bits each)."""
    value = unixdays % _DAY_MODULUS
    high = (value >> 5) & 0x1F
    low = value & 0x1F
    return _BASE32_ALPHABET[high] + _BASE32_ALPHABET[low]


def _timestamp_value(tt: str) -> int:
    """Decode 2 base32 chars back to a 0..1023 day value.

    Raises ``ValueError`` (via ``str.index``) for any character outside the
    base32 alphabet — callers treat that as "not valid", not a crash.
    """
    high = _BASE32_ALPHABET.index(tt[0].upper())
    low = _BASE32_ALPHABET.index(tt[1].upper())
    return (high << 5) | low


def _timestamp_valid(tt: str, now: float) -> bool:
    """RFC-less libsrs2 day-window check: ``age = (now_days - decoded) mod 1024``.

    Valid when ``age <= _MAX_AGE_DAYS`` (up to 21 days stale) or
    ``age >= _DAY_MODULUS - 1`` (decoded is "tomorrow" — ~1 day of future
    clock skew tolerance). Anything else — including a TT that doesn't
    decode as base32 at all — is invalid.
    """
    try:
        decoded = _timestamp_value(tt)
    except ValueError:
        return False
    now_days = int(now // 86400) % _DAY_MODULUS
    age = (now_days - decoded) % _DAY_MODULUS
    return age <= _MAX_AGE_DAYS or age >= _DAY_MODULUS - 1


def _mac(secret: str, tt: str, domain: str, local: str) -> str:
    """The MAC field: first :data:`MAC_LENGTH` chars of
    ``base64(HMAC-SHA1(secret, (tt@domain@local).lower()))``.

    '@' is what tells the fields apart. ``tt`` is always 2 chars and a domain never holds an
    '@' (it is what follows the address's last one, and :func:`srs_reverse` refuses one that
    does), so two different (tt, domain, local) never make the same text.
    """
    data = f"{tt}@{domain}@{local}".lower().encode("utf-8")
    digest = hmac.new(secret.encode("utf-8"), data, hashlib.sha1).digest()
    return base64.b64encode(digest).decode("ascii")[:MAC_LENGTH]


def _legacy_mac(secret: str, tt: str, domain: str, local: str) -> str:
    """The MAC field as this server made it before the MAC was lengthened: first
    :data:`LEGACY_MAC_LENGTH` chars of ``base64(HMAC-SHA1(secret, (tt+domain+local).lower()))``, the
    fields run together.

    Only for decoding the addresses minted back then, never for minting.
    """
    data = (tt + domain + local).lower().encode("utf-8")
    digest = hmac.new(secret.encode("utf-8"), data, hashlib.sha1).digest()
    return base64.b64encode(digest).decode("ascii")[:LEGACY_MAC_LENGTH]


def srs_forward(
    envelope_from: str, our_domain: str, secret: str, *, now: float | None = None
) -> str:
    """Rewrite an envelope sender to bounce back through ``our_domain``.

    ``"alice@ext.com"`` -> ``"SRS0=HHHHHHHH=TT=ext.com=alice@our_domain"``.

    A null return-path (``""`` or ``"<>"``) is returned unchanged — a bounce
    (``MAIL FROM:<>``) must never itself be rewritten to something that could
    bounce again.

    An ``envelope_from`` that is already an SRS address (``SRS0=``/``SRS1=``,
    case-insensitive) is NOT unwrapped or chained per the real SRS1 scheme —
    that's deferred (a single-forwarder deployment essentially never
    double-forwards). Instead it is re-wrapped as a plain SRS0 of the whole
    thing: since ``origlocal``/``origdomain`` are simply "whatever sits
    before/after the last ``@``", an already-SRS0 address's entire local-part
    (including its own ``SRS0=...`` prefix) becomes the new ``origlocal``
    unchanged — no special-casing needed, it falls out of the ordinary
    split-on-last-``@`` below.
    """
    if envelope_from in ("", "<>"):
        return ""
    if "@" not in envelope_from:
        raise SrsMalformed("envelope_from is not a valid address")
    origlocal, _, origdomain = envelope_from.rpartition("@")
    when = time.time() if now is None else now
    tt = _timestamp(int(when // 86400))
    mac = _mac(secret, tt, origdomain, origlocal)
    return f"SRS0={mac}={tt}={origdomain}={origlocal}@{our_domain}"


def srs_reverse(srs0_localpart: str, secret: str, *, now: float | None = None) -> str:
    """Decode an ``SRS0=...`` local-part back to ``local@domain``.

    Raises :class:`SrsMalformed` if the local-part isn't a well-formed SRS0
    string, :class:`SrsBadHash` if the MAC doesn't match (checked BEFORE the
    timestamp — fail closed on a bad hash regardless of freshness), or
    :class:`SrsExpired` if the MAC is valid but the timestamp is outside the
    validity window.

    A MAC of the old 4-char length (:data:`LEGACY_MAC_LENGTH`) is checked the old way until
    :data:`LEGACY_MAC_UNTIL`; from then on it is :class:`SrsExpired` without looking at the MAC,
    so a wrong guess and a right one are answered alike.
    """
    if not is_srs(srs0_localpart):
        raise SrsMalformed("not an SRS0 local-part")

    # "SRS0=HHHHHHHH=TT=domain=local".split("=", 4) -> ["SRS0","HHHHHHHH","TT","domain","local"];
    # maxsplit=4 stops after the 4th "=" so a "local" containing "=" survives intact.
    parts = srs0_localpart.split("=", 4)
    if len(parts) != 5 or parts[0].upper() != "SRS0":
        raise SrsMalformed("not a well-formed SRS0 local-part")
    _tag, mac, tt, domain, local = parts
    if len(mac) not in (MAC_LENGTH, LEGACY_MAC_LENGTH) or len(tt) != 2 or "@" in domain:
        raise SrsMalformed("malformed SRS0 hash/timestamp field")

    when = time.time() if now is None else now
    if len(mac) == LEGACY_MAC_LENGTH:
        if when >= LEGACY_MAC_UNTIL.timestamp():
            raise SrsExpired("the 4-char SRS hash form is no longer accepted")
        expected_mac = _legacy_mac(secret, tt, domain, local)
    else:
        expected_mac = _mac(secret, tt, domain, local)
    if not hmac.compare_digest(mac, expected_mac):
        raise SrsBadHash("SRS hash mismatch")

    if not _timestamp_valid(tt, when):
        raise SrsExpired("SRS timestamp outside validity window")

    return f"{local}@{domain}"
