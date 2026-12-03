"""Rolling a mailbox's sync epoch: the operator's "every client resyncs from scratch".

:attr:`Mailbox.sync_epoch <pyexchangeserver.store.models.Mailbox.sync_epoch>` is the random tag
every sync token the server hands out carries. It exists so that a database restored from a backup
(the change-number counter rolled back) cannot honour a token minted after the restore point; the
protocols each answer a token from another epoch with their own "start over":

* EAS: the SyncKey fails to parse -- Status 3 for Sync, 9 for FolderSync and the folder commands, 4
  for GetItemEstimate -- and the device re-primes from SyncKey ``0``;
* EWS SyncFolderItems / SyncFolderHierarchy: the SyncState decodes as PRIME, a full sync from
  watermark 0 (every folder / item as ``Create``); a pull subscription's old Watermark is
  ``ErrorInvalidWatermark`` and the client subscribes again.

Rolling it on purpose gives an operator that signal for ONE mailbox without restoring anything --
the supported way to clear clients that cached a bad state (a direct database edit is the wrong
tool). It touches nothing else: no item, no change number, no device partnership (only the record
of what each device holds is cleared).
"""

from __future__ import annotations

from uuid import uuid4

from sqlalchemy import delete, select, update
from sqlalchemy.orm import Session

from .models import Device, Mailbox, SyncHeld, SyncState


def roll_sync_epoch(session: Session, mailbox: Mailbox) -> tuple[str, str]:
    """Give ``mailbox`` a fresh sync epoch; return ``(old, new)``.

    Runs in the caller's transaction (flushes, never commits); a live server serializes with it on
    the database's write lock.
    """
    old = mailbox.sync_epoch
    new = uuid4().hex
    while new == old:
        new = uuid4().hex  # a 1-in-2**122 draw; the loop keeps "a fresh epoch" exact
    mailbox.sync_epoch = new
    # Every EAS device re-primes from SyncKey 0 and holds nothing then: its held-item record
    # (eas/held.py) goes with the keys it was written against.
    states = select(SyncState.id).join(Device).where(Device.user_id == mailbox.owner_user_id)
    session.execute(delete(SyncHeld).where(SyncHeld.sync_state_id.in_(states)))
    session.execute(update(SyncState).where(SyncState.id.in_(states)).values(held_tracked=False))
    session.flush()
    return old, new
