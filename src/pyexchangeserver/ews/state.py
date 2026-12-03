"""EWS SyncState codec.

An EWS SyncState is an opaque string the client stores and echoes verbatim
([MS-OXWSSYNC] §1.3/§3.1.1 — the server is free to choose the encoding). Like
the EAS SyncKey (:mod:`pyexchangeserver.eas.synckey`) it carries
``(sync_epoch, watermark)`` so that:

* a delta resumes from the right change-number watermark, and
* a stale token — e.g. after the SQLite DB is restored from backup and the
  change-number counter rolls back — is detected (epoch mismatch) and answered
  with a full resync rather than silently going dead.

Unlike the EAS key it is base64-wrapped: EWS SyncStates are conventionally
opaque blobs, and the wrapping keeps clients (and tests) from growing
dependencies on the internal ``epoch.watermark`` layout. An absent or empty
SyncState means priming — the client has no state and wants a full sync from
watermark 0.

Decoding is three-way (:class:`SyncStateKind`): absent/stale tokens prime, a
current-epoch token resumes, and a token that is present but was never issued
by this server is rejected with ErrorInvalidSyncStateData rather than being
silently repriced as a full sync ([MS-OXWSSYNC] §3.1.4.1/§3.1.4.2, R5188/R518).

SyncFolderItems uses the ``(epoch, watermark)`` token above, bound to the folder it was issued
for (:func:`encode_item_sync_state`; the plain token is still accepted from a client that holds
one). SyncFolderHierarchy uses a scoped one that also carries the folders the client holds (the
last section of this module).
"""

from __future__ import annotations

import base64
import re
from collections.abc import Collection
from dataclasses import dataclass
from enum import Enum, auto

#: Version tag inside the encoded SyncState payload.
_STATE_TAG = "s1"
#: Version tag of a SyncFolderItems payload bound to its folder.
_ITEMS_TAG = "i1"
#: Version tag of a SyncFolderItems payload that also carries the complete floor.
_ITEMS_FLOOR_TAG = "i2"
#: Version tag of a SyncFolderHierarchy payload, which also carries its scope and membership.
_HIERARCHY_TAG = "h1"
#: A hierarchy SyncState names at most this many folders (a client-controlled string must not
#: make the server expand an absurd range).
MAX_HIERARCHY_MEMBERS = 100_000


class SyncStateKind(Enum):
    """How an inbound SyncState resolves against the mailbox's current epoch."""

    PRIME = auto()  # absent/empty, or a server token from a stale epoch: sync from 0
    RESUME = auto()  # a current-epoch server token: resume from its watermark
    INVALID = auto()  # present but not a server-issued token: ErrorInvalidSyncStateData


@dataclass(frozen=True)
class SyncStateDecode:
    """A decoded SyncState: its :class:`SyncStateKind` and resume watermark.

    ``watermark`` is the change number to resume from — 0 for PRIME (and for
    INVALID, where the caller faults before it is used).

    ``floor`` is the complete floor of an item state (:func:`encode_item_sync_state`): the
    watermark of the client's last COMPLETE sync, 0 when the state does not carry one;
    ``floor_clean`` is False once a request WITH a window has been answered since, after which a
    later complete sync no longer raises the floor (the window may have left out items that
    changed, so the client does not hold the content of everything as of its watermark).
    """

    kind: SyncStateKind
    watermark: int = 0
    floor: int = 0
    floor_clean: bool = True


#: The largest number a state may carry (a change number is a signed 64-bit column).
_MAX_NUMBER = 2**63 - 1


def _number(text: str) -> int | None:
    """``text`` as a number a state may carry: ASCII digits only (no sign, space or underscore)
    and at most 2**63-1, else None."""
    if not (text.isascii() and text.isdigit()):
        return None
    value = int(text) if len(text) < 30 else _MAX_NUMBER + 1
    return value if value <= _MAX_NUMBER else None


def encode_sync_state(epoch: str, watermark: int) -> str:
    """Encode ``(epoch, watermark)`` into an opaque SyncState string."""
    raw = f"{_STATE_TAG}.{epoch}.{watermark}".encode("ascii")
    return base64.urlsafe_b64encode(raw).decode("ascii")


def decode_sync_state(value: str | None, current_epoch: str) -> SyncStateDecode:
    """Classify an inbound SyncState against ``current_epoch``.

    An absent or empty value is priming. A value that base64-decodes to our
    ``s1.<epoch>.<watermark>`` token resumes from its watermark when the epoch
    matches, and re-primes (a full sync from 0) when it does not — the
    backup-restore counter-rollback case. A value that is present but does not
    decode to one of our tokens (bad base64, wrong tag or arity, a non-numeric
    or negative watermark) is INVALID: the caller answers
    ErrorInvalidSyncStateData, not a silent reprime of a client that believes
    it holds valid state.
    """
    if value is None or not value.strip():
        return SyncStateDecode(SyncStateKind.PRIME)
    try:
        raw = base64.urlsafe_b64decode(value.strip().encode("ascii")).decode("ascii")
    except ValueError:  # covers binascii.Error and Unicode*Error
        return SyncStateDecode(SyncStateKind.INVALID)
    parts = raw.split(".")
    if len(parts) != 3 or parts[0] != _STATE_TAG:
        return SyncStateDecode(SyncStateKind.INVALID)
    watermark = _number(parts[2])
    if watermark is None:
        return SyncStateDecode(SyncStateKind.INVALID)
    if parts[1] != current_epoch:  # a token we issued, but from a rolled-back epoch
        return SyncStateDecode(SyncStateKind.PRIME)
    return SyncStateDecode(SyncStateKind.RESUME, watermark)


def encode_item_sync_state(
    epoch: str, watermark: int, folder_fid: int, floor: int = 0, floor_clean: bool = True
) -> str:
    """Encode a SyncFolderItems state: ``(epoch, watermark)`` bound to the folder it was issued
    for, so a state replayed against another folder is recognised (see
    :func:`decode_item_sync_state`), and the complete floor ``floor``.

    The floor is the watermark of the last response that ended the range with no
    NumberOfDays/MaximumCount/MinimumCount window: the client holds the content of every item as
    of that change number. (The watermark alone says less: a paged sync only promises the changes
    it reported.) A continuation page keeps the floor it was given; priming starts at 0.
    ``floor_clean`` is False after a response to a request with a window: the floor then stays
    where it is for good (see :class:`SyncStateDecode`)."""
    clean = int(floor_clean)
    raw = f"{_ITEMS_FLOOR_TAG}.{epoch}.{watermark}.{folder_fid}.{floor}.{clean}".encode("ascii")
    return base64.urlsafe_b64encode(raw).decode("ascii")


def decode_item_sync_state(
    value: str | None, current_epoch: str, folder_fid: int
) -> SyncStateDecode:
    """Classify an inbound SyncFolderItems state against the epoch and the requested folder.

    Like :func:`decode_sync_state`, plus the folder binding: a token issued for ANOTHER folder is
    INVALID -- its watermark describes a different folder's changes, and resuming this one from it
    would silently skip every older item here ([MS-OXWSSYNC] 3.1.4.2: ErrorInvalidSyncStateData).
    The unbound ``s1`` token an earlier build handed out still resumes (it cannot say which folder
    it was for; the response replaces it with a bound one), and so does the bound ``i1`` token
    (``epoch.watermark.fid``, no floor): both decode with floor 0 (and a clean one), which only
    means a read toggle is reported as a ``t:Update`` until the client's next complete sync, so no
    client resyncs on upgrade.
    """
    if value is None or not value.strip():
        return SyncStateDecode(SyncStateKind.PRIME)
    try:
        raw = base64.urlsafe_b64decode(value.strip().encode("ascii")).decode("ascii")
    except ValueError:
        return SyncStateDecode(SyncStateKind.INVALID)
    parts = raw.split(".")
    if parts[0] == _STATE_TAG:
        return decode_sync_state(value, current_epoch)
    if parts[0] == _ITEMS_TAG and len(parts) == 4:
        floor_text, clean_text = "0", "1"
    elif parts[0] == _ITEMS_FLOOR_TAG and len(parts) == 6:
        floor_text, clean_text = parts[4], parts[5]
    else:
        return SyncStateDecode(SyncStateKind.INVALID)
    watermark, bound_fid = _number(parts[2]), _number(parts[3])
    floor, clean = _number(floor_text), _number(clean_text)
    if watermark is None or bound_fid is None or floor is None or clean not in (0, 1):
        return SyncStateDecode(SyncStateKind.INVALID)
    if parts[1] != current_epoch:  # a token we issued, but from a rolled-back epoch
        return SyncStateDecode(SyncStateKind.PRIME)
    if bound_fid != folder_fid:
        return SyncStateDecode(SyncStateKind.INVALID)
    return SyncStateDecode(SyncStateKind.RESUME, watermark, min(floor, watermark), bool(clean))


# --------------------------------------------------------------------------- #
# SyncFolderHierarchy: a state bound to its scope, carrying the folders the client holds
# --------------------------------------------------------------------------- #
#
# A hierarchy sync is scoped ([MS-OXWSSYNC] 3.1.4.1.3.6 SyncFolderId: the folder whose
# descendants are synced) and a folder can enter or leave the scope without its own change
# number moving (a subtree move reparents only its top folder), so a watermark alone cannot say
# what the client holds. The state therefore carries, besides ``(epoch, watermark)``:
#
# * the scope -- the fid of the folder the sync was rooted at, so a state replayed against
#   another scope is rejected (ErrorInvalidSyncStateData) instead of silently producing a delta
#   against the wrong set; and
# * the membership -- the fids the client holds in that scope, as sorted ranges ("1-12,40"),
#   against which the next sync computes Create / Update / Delete exactly.
#
# Real Exchange's SyncState is likewise a snapshot (a gzip'd ID set), not a bare counter.
# SyncFolderItems keeps the plain ``s1`` token above.

_RANGE = re.compile(r"(\d+)(?:-(\d+))?")


def _encode_ranges(fids: Collection[int]) -> str:
    ordered = sorted(fids)
    pieces: list[str] = []
    start = previous = None
    for fid in ordered:
        if previous is not None and fid == previous + 1:
            previous = fid
            continue
        if start is not None:
            pieces.append(str(start) if start == previous else f"{start}-{previous}")
        start = previous = fid
    if start is not None:
        pieces.append(str(start) if start == previous else f"{start}-{previous}")
    return ",".join(pieces)


def _decode_ranges(text: str) -> frozenset[int] | None:
    """The fid set a range list names, or None if it is malformed or names too many."""
    if not text:
        return frozenset()
    fids: set[int] = set()
    total = 0
    for piece in text.split(","):
        match = _RANGE.fullmatch(piece)
        if match is None:
            return None
        low = int(match.group(1))
        high = int(match.group(2)) if match.group(2) is not None else low
        if high < low:
            return None
        total += high - low + 1
        if total > MAX_HIERARCHY_MEMBERS:
            return None
        fids.update(range(low, high + 1))
    return frozenset(fids)


@dataclass(frozen=True)
class HierarchyStateDecode:
    """A decoded SyncFolderHierarchy state.

    ``members`` is the set of fids the client holds in the scope. ``None`` with
    :attr:`SyncStateKind.RESUME` is a pre-scoping ``s1`` token, which carried no membership: the
    caller derives it from the watermark.
    """

    kind: SyncStateKind
    watermark: int = 0
    members: frozenset[int] | None = None


def encode_hierarchy_state(
    epoch: str, watermark: int, scope_fid: int, members: Collection[int]
) -> str:
    """Encode a SyncFolderHierarchy state: ``(epoch, watermark)``, scope, and the folders held."""
    raw = f"{_HIERARCHY_TAG}.{epoch}.{watermark}.{scope_fid}.{_encode_ranges(members)}"
    return base64.urlsafe_b64encode(raw.encode("ascii")).decode("ascii")


def decode_hierarchy_state(
    value: str | None, current_epoch: str, scope_fid: int, *, accept_flat: bool
) -> HierarchyStateDecode:
    """Classify an inbound SyncFolderHierarchy state against the epoch and the requested scope.

    Absent/empty primes. A malformed token is INVALID. A token of a rolled-back epoch primes
    (the backup-restore case, as for SyncFolderItems). A token issued for another scope is
    INVALID: its membership describes a different set of folders, and applying it here would
    answer with a wrong delta.

    ``accept_flat`` admits the pre-scoping ``s1`` token (watermark only), which described the
    whole mailbox minus the IPM root row; it is only meaningful for the scope that sync
    approximated -- the IPM subtree -- so the caller passes True for that scope alone.
    """
    if value is None or not value.strip():
        return HierarchyStateDecode(SyncStateKind.PRIME)
    try:
        raw = base64.urlsafe_b64decode(value.strip().encode("ascii")).decode("ascii")
    except ValueError:
        return HierarchyStateDecode(SyncStateKind.INVALID)
    parts = raw.split(".", 4)
    invalid = HierarchyStateDecode(SyncStateKind.INVALID)
    if parts[0] == _STATE_TAG and len(parts) == 3:
        flat = decode_sync_state(value, current_epoch)
        if flat.kind is SyncStateKind.RESUME and not accept_flat:
            return invalid
        return HierarchyStateDecode(flat.kind, flat.watermark)
    if parts[0] != _HIERARCHY_TAG or len(parts) != 5:
        return invalid
    try:
        watermark = int(parts[2])
        scope = int(parts[3])
    except ValueError:
        return invalid
    members = _decode_ranges(parts[4])
    if watermark < 0 or scope < 0 or members is None:
        return invalid
    if parts[1] != current_epoch:  # a token we issued, but from a rolled-back epoch
        return HierarchyStateDecode(SyncStateKind.PRIME)
    if scope != scope_fid:
        return invalid
    return HierarchyStateDecode(SyncStateKind.RESUME, watermark, members)
