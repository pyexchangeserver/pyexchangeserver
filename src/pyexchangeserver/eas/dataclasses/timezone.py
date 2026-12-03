"""EAS TimeZone blob codec ([MS-ASDTYPE] 2.7 / Win32 TIME_ZONE_INFORMATION).

The encoder lives in :mod:`pyexchangeserver.content.tzblob` (the content layer, so the
iMIP/delivery layer can build blobs without importing the EAS package); this module
re-exports it for the EAS data classes and keeps the EAS compact-dateTime helper.
"""

from __future__ import annotations

from datetime import UTC, datetime

from ...content.tzblob import encode_rules, encode_timezone, utc_blob

__all__ = ["encode_rules", "encode_timezone", "now_utc_compact", "utc_blob"]


def now_utc_compact() -> str:
    """The current UTC time in the EAS compact calendar dateTime (yyyyMMddTHHmmssZ)."""
    return datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
