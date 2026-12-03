"""Device-partnership administration.

Device rows are normally written only by the EAS transport
(:func:`pyexchangeserver.eas.transport.get_or_create_device`); this module is
the admin-side counterpart, backing ``pyexchange-admin remove-device`` — the
stand-in for Exchange's ``Remove-ActiveSyncDevice`` in the MS-ASCMD
Interop-TestSuites SUT-control script (``interop/sut-scripts/DeleteDevice.ps1``).

Removal is safe to run against a live server: the transport re-reads the
Device row from the database on every request and re-creates the partnership
(fresh policy key, sync keys back to 0) on the next one — exactly the reset
the suite's ``ClearDevice`` helper is after.
"""

from __future__ import annotations

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from .models import Device, OutboundMessage, User


def remove_devices(session: Session, user: User, device_id: str | None = None) -> int:
    """Delete the user's device partnerships; returns how many were removed.

    ``device_id=None`` removes them all (the stock SUT script's semantics).
    Deletion goes through the ORM so each device's :class:`SyncState` rows
    cascade with it (the FK carries no database-level ON DELETE). Queued
    :class:`OutboundMessage` rows are detached (``device_id`` set to NULL, the
    same shape as SMTP-submitted mail) rather than deleted — removing a
    partnership must not drop accepted mail, and their FK would otherwise
    block the delete under ``PRAGMA foreign_keys=ON``.

    Does NOT roll the owning mailbox's ``sync_epoch``. An earlier version of
    this function did, as a workaround for a real defect: a re-provisioned
    device is known to replay its stale, pre-removal, non-zero cached SyncKey
    rather than re-prime (only the folder hierarchy visibly re-primes), and
    the server used to accept that claim uncritically — computing an empty
    delta against an already-consumed watermark and, on the resulting quiet
    no-Commands poll, never calling
    :func:`~pyexchangeserver.eas.commands.base.advance_sync_state`. That
    stranded the freshly re-minted (post-removal) SyncState row at watermark 0
    forever: an empty inbox and a permanent Ping/Sync busy loop (Ping reads
    the stuck watermark-0 row against the mailbox's real high-water mark and
    reports "changed" every time; Sync answers quiet every time). Rolling
    ``sync_epoch`` masked this by making the stale key's epoch mismatch, so
    the next presentation drew Status 3/9 (invalid key) instead — but
    ``sync_epoch`` is *mailbox-wide* (there is no per-device epoch in this
    schema), so invalidating ONE stale key this way forced every OTHER EAS
    device sharing the mailbox to re-prime. That collateral
    damage landed on every removal, scaled by how many other devices
    existed, not by how many were actually named for removal.

    The defect is now fixed at its actual source instead of papered over
    here: ``eas/commands/sync.py``, ``foldersync.py``, and ``folderops.py``
    all reject a non-priming presented SyncKey when no :class:`SyncState` row
    exists for the (device, collection) making the claim
    (``eas/commands/base.py::find_sync_state``) — the same invalid-key status
    an unparseable key already draws, Status 3 for Sync/RI, Status 9 for
    FolderSync/FolderCreate/FolderDelete/FolderUpdate. A device whose
    partnership was removed and cascade-deleted its SyncState rows can no
    longer talk a re-minted row into honoring its stale watermark, so nothing
    upstream needs the epoch roll to protect it anymore, and this function
    performs no mailbox-wide side effect at all: removing one device now
    disturbs none of the other EAS devices on the mailbox. ``sync_epoch`` reverts to its one
    remaining, documented purpose (see the store model docstring):
    a mailbox-wide backup-restore signal, changed only when the change-number
    counter itself rolls back.
    """
    stmt = select(Device).where(Device.user_id == user.id)
    if device_id is not None:
        stmt = stmt.where(Device.device_id == device_id)
    devices = session.scalars(stmt).all()
    if devices:
        session.execute(
            update(OutboundMessage)
            .where(OutboundMessage.device_id.in_([device.id for device in devices]))
            .values(device_id=None)
        )
    for device in devices:
        session.delete(device)
    session.flush()
    return len(devices)
