"""PidLidGlobalObjectId encoding ([MS-OXOCAL] 2.2.1.27).

EAS surfaces a meeting request's identity as ``email:GlobalObjId`` — the base64 of
this binary structure. Clients correlate an invite, its updates, and the resulting
calendar item by this value, so it MUST be stable for a given iCalendar UID. We
emit the "vCal-Uid" data form, which round-trips an arbitrary UID string.
"""

from __future__ import annotations

import struct

# Fixed identifier prefixing every Global Object ID ([MS-OXOCAL] 2.2.1.27).
_BYTE_ARRAY_ID = bytes.fromhex("040000008200E00074C5B7101A82E008")
# Data envelope for a UID-carried id: literal "vCal-Uid" + version 1 ... trailing NUL.
_VCAL_UID = b"vCal-Uid"
_VCAL_VERSION = struct.pack("<I", 1)


def encode_global_obj_id(uid: str) -> bytes:
    """Encode an iCalendar UID as a PidLidGlobalObjectId byte string."""
    # RFC 5545 permits non-ASCII UIDs; encode UTF-8 so distinct UIDs stay distinct
    # (an "ascii"/"replace" mapping collapses e.g. "café"/"cafè" to one id).
    data = _VCAL_UID + _VCAL_VERSION + uid.encode("utf-8") + b"\x00"
    return (
        _BYTE_ARRAY_ID
        + b"\x00\x00\x00\x00"  # YH YL Month Day — 0 for a non-exception instance
        + b"\x00" * 8  # CreationTime (FILETIME) — unused, 0
        + b"\x00" * 8  # reserved
        + struct.pack("<I", len(data))
        + data
    )


def decode_global_obj_id(blob: bytes) -> str | None:
    """Recover the UID from a "vCal-Uid" Global Object ID, or ``None`` if absent."""
    marker = blob.find(_VCAL_UID)
    if marker < 0:
        return None
    payload = blob[marker + len(_VCAL_UID) + len(_VCAL_VERSION) :]
    return payload.rstrip(b"\x00").decode("utf-8", "replace") or None
