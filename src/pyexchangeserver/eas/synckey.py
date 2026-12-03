"""EAS SyncKey codec.

An EAS SyncKey is an opaque string (<= 64 chars) the client stores and echoes.
We encode ``(sync_epoch, watermark, nonce)`` into it so that:

* a delta resumes from the right change-number watermark,
* a stale token — e.g. after the SQLite DB is restored from backup and the
  change-number counter rolls back, once the operator has rolled the epochs with
  ``reset-sync --all`` — is detected (epoch mismatch) and answered with a resync
  rather than silently going dead (the sync_epoch protocol-layer contract), and
* every mint is unique, even at the same watermark: a key minted for a second
  device must differ from the one an operation on the first device returned at
  the same hierarchy state ([MS-ASCMD] R5020, S04_TC08). The nonce carries no
  state — parsing ignores it, so pre-nonce ``epoch.watermark`` tokens stay
  valid.

``"0"`` is the reserved priming key: the client has no state yet and wants a
full (re)sync from watermark 0.
"""

from __future__ import annotations

from dataclasses import dataclass
from uuid import uuid4

PRIMING_KEY = "0"


@dataclass(slots=True)
class SyncKeyValue:
    epoch: str
    watermark: int


def encode_sync_key(epoch: str, watermark: int) -> str:
    """Encode ``(epoch, watermark)`` into an opaque, per-mint-unique SyncKey."""
    return f"{epoch}.{watermark}.{uuid4().hex[:8]}"


def parse_sync_key(sync_key: str, epoch: str) -> SyncKeyValue | None:
    """Parse a SyncKey, validating the epoch.

    Returns a :class:`SyncKeyValue` with ``watermark == 0`` for the priming key,
    the decoded value for a valid token, or ``None`` if the token is malformed or
    its epoch does not match (caller should force a resync). Everything past the
    watermark (the uniqueness nonce) is ignored.
    """
    if sync_key == PRIMING_KEY:
        return SyncKeyValue(epoch=epoch, watermark=0)
    parts = sync_key.split(".")
    if len(parts) < 2 or parts[0] != epoch:
        return None
    try:
        return SyncKeyValue(epoch=epoch, watermark=int(parts[1]))
    except ValueError:
        return None


def is_priming(sync_key: str) -> bool:
    return sync_key == PRIMING_KEY
