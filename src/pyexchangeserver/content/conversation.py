"""Conversation identity/index derivation ([MS-ASEMAIL] / [MS-OXOMSG]).

Stdlib-only so both protocol layers can share one derivation: ``delivery.py``
stamps ``conversation_id``/``conversation_index`` at ingest, and
``eas/dataclasses/email.py`` falls back to the same synthesis when the store
carries no thread state. Neither may import the other's package, so the shared
rule lives here (the ``delivery.RECURRENCE_KEY``-redefinition precedent for a
value; here it is real code).

**Conscious deviation, [MS-OXOMSG] §2.2.1.3:** that section specifies the 5 header
bytes of a ConversationIndex as FILETIME bits 16-55. Our header stamp is instead
``int(unix_seconds) & 0xFFFFFFFFFF`` — the PRE-EXISTING synthesis format every
already-synced device has seen. A given item must forever report the same
ConversationIndex ([MS-ASEMAIL] R350 continuity), which beats spec precision on a
field opaque to our client set. Only the header ABSOLUTE time deviates; the
child-block DELTAS below ARE spec-encoded real elapsed time (FILETIME 100ns
units), so Outlook-class clients that order by the index get correct deltas.
"""

from __future__ import annotations

import hashlib
import re
from datetime import datetime

#: One identifier, with its angle brackets. One of more than 997 characters is none: a line of a
#: message holds 998 at most (RFC 5322 section 2.1.1), and one that is folded begins with a blank.
_MSGID_TOKEN = re.compile(r"<[^<>\s]{1,995}>")
#: One that has lost its end: ``<17663@shop.example``, or a blank before the bracket that closes it.
_MSGID_OPEN = re.compile(r"<[^<>\s@]+@[^<>\s]+")


def conversation_guid(seed: str) -> bytes:
    """The deterministic 16-byte conversation identity for ``seed``."""
    return hashlib.sha256(seed.encode("utf-8")).digest()[:16]


def conversation_id_hex(guid: bytes) -> str:
    """The 32-char uppercase hex ConversationId string for a 16-byte ``guid``."""
    return guid.hex().upper()


def root_index(guid: bytes, when: datetime | None) -> bytes:
    """A 22-byte root ConversationIndex ([MS-OXOMSG] 2.2.1.3 header).

    One reserved 0x01 byte, a 5-byte time stamp (``when`` unix-seconds masked to
    40 bits; ``None`` -> zero — see the module deviation note), then the GUID.
    """
    ticks = int(when.timestamp()) if when is not None else 0
    stamp = (ticks & 0xFFFFFFFFFF).to_bytes(5, "big")
    return b"\x01" + stamp + guid


def child_index(parent_index: bytes, when: datetime, child_seed: str) -> bytes:
    """Append one [MS-OXOMSG] 2.2.1.3 response-level block to ``parent_index``.

    The 5-byte block is a 4-byte time-delta word (from the parent header's stamp,
    real elapsed FILETIME 100ns units) plus a final byte derived from
    ``child_seed`` — the spec's random/sequence byte, made DETERMINISTIC from the
    child's Message-ID so identical inputs (INCLUDING timestamp) reproduce
    identical indexes. The child's 22-byte prefix equals the parent index, the
    property threading clients key on.

    Corrupt-parent guard: a ``parent_index`` shorter than 22 bytes has no GUID at
    ``[6:22]``, so mint a fresh 22-byte root from the child's own seed instead of
    reading garbage. ConversationId still inherits from the parent ROW in that
    branch (delivery tier 1), so grouping survives even though the index-prefix
    property does not.
    """
    if len(parent_index) < 22:
        return root_index(conversation_guid(child_seed), when)
    root_secs = int.from_bytes(parent_index[1:6], "big")
    delta_ft = max(0, int(when.timestamp()) - root_secs) * 10_000_000
    # The 4-byte word encodes the parent->child delta: below the 2**49 (~1.7 year)
    # FILETIME threshold a fine-grained code (>> 18) with the high bit clear;
    # beyond it a coarse code (>> 23) with bit 31 set as the code flag.
    word = delta_ft >> 18 if delta_ft < 2**49 else min(delta_ft >> 23, 2**31 - 1) | (1 << 31)
    tail = hashlib.sha256(child_seed.encode("utf-8")).digest()[0]
    return parent_index + word.to_bytes(4, "big") + bytes([tail])


def message_id(text: str | None) -> str | None:
    """The identifier a ``Message-ID`` field with this ``text`` gives its message: the first
    ``<...>`` in it (one that is not closed is closed, or no answer could name the message), or the
    text itself, trimmed, when it has none; None when it says nothing.

    The one reading of it. A message is stored under this, a second copy of the message is looked
    up by it (:mod:`~pyexchangeserver.smtp.duplicates`), and an answer names the message by it, as
    :func:`message_id_tokens` reads the answer. White space and comments may stand behind the
    identifier (RFC 5322 section 3.6.4) and are no part of it."""
    text = (text or "").strip()
    found = _MSGID_TOKEN.search(text)
    if found is None and (begun := _MSGID_OPEN.match(text)) is not None:
        found = _MSGID_TOKEN.match(f"{begun.group()}>")
    return found.group() if found is not None else text or None


def message_id_tokens(*header_values: str | None) -> list[str]:
    """Angle-bracket message-id tokens across ``header_values``, deduped in order.

    The regex cannot match whitespace or CR/LF, so every token is header-safe by
    construction — the header-stamping items (5, 6) rely on this to tokenize a
    folded/injection-shaped References value without smuggling control characters.
    """
    seen: dict[str, None] = {}
    for value in header_values:
        if not value:
            continue
        for token in _MSGID_TOKEN.findall(value):
            token = token.strip()
            if token not in seen:
                seen[token] = None
    return list(seen)


#: Reply / forward markers a subject accumulates ("Re: Fwd: AW: ..."), in the languages mail clients
#: localize them to. A trailing ``[n]`` counter ("Re[2]:") belongs to the marker. The blanks are
#: possessive: with two ``\s*`` side by side a marker and a long run of blanks without a colon was
#: tried at every split of the run, which took time with the square of the subject's length.
_SUBJECT_MARKERS = re.compile(
    r"^\s*+(?:(?:re|fw|fwd|aw|wg|sv|vs|antw|tr|rv|res|enc|rif|odp|\u56de\u590d|\u7b54\u590d|\u8f6c\u53d1)"
    r"\s*+(?:\[\d+\])?\s*+[:\uff1a]\s*+)++",
    re.IGNORECASE,
)


def thread_topic(subject: str) -> str:
    """The conversation topic of a subject: the subject without its reply/forward markers
    (``email:ThreadTopic``, [MS-ASEMAIL] 2.2.2.77 -- PidTagConversationTopic)."""
    return _SUBJECT_MARKERS.sub("", subject).strip()
