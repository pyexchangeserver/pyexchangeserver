"""Atomic allocation of the per-mailbox 64-bit counters.

Folder ids (``fid``), item ids (``mid``) and change numbers are all drawn from
monotonic counters owned by the :class:`~pyexchangeserver.store.models.Mailbox`
row, mirroring how Exchange allocates FIDs/MIDs/CNs from a per-database global
counter. ``fid`` and ``mid`` share one counter so a folder and an item can never
collide on a value.

Allocation is a single ``UPDATE ... RETURNING`` — statement-atomic, so there is
no lost-update race. **Correctness beyond that depends on the single-writer
invariant**: change-number *allocation order* must equal *commit-visibility
order*, which holds only while every mutation runs in a serialized write
transaction (``BEGIN IMMEDIATE``, configured in :mod:`.database`). This must be
revisited before any multi-writer backend.

Read the live counter with :func:`current_watermark`, never off an ORM instance
in the identity map — a stale in-session ``Mailbox.next_change_number`` produces
off-by-one watermarks.

Protocol-ID derivation contract (kept here so it stays with the allocators):
EAS ``ServerId = str(mid)``, ``CollectionId = str(fid)``; ``mid``/``fid`` are
never re-minted (a move keeps the ``mid``), satisfying the 16.1 stable-ServerId
requirement. EWS ``ItemId`` wraps ``(mailbox, mid)`` and ``ChangeKey`` encodes
``change_number``. A future opaque-ID codec should reserve a leading
version/type discriminator; EAS ServerIds must stay within 64 chars.
"""

from __future__ import annotations

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from .changes import note_mailbox_change
from .models import Mailbox


def allocate_object_ids(session: Session, mailbox_id: int, count: int = 1) -> list[int]:
    """Reserve ``count`` object ids (for fids and/or mids) and return them."""
    if count < 1:
        raise ValueError("count must be >= 1")
    new_value = session.execute(
        update(Mailbox)
        .where(Mailbox.id == mailbox_id)
        .values(next_object_id=Mailbox.next_object_id + count)
        .returning(Mailbox.next_object_id)
    ).scalar_one()
    return list(range(new_value - count, new_value))


def allocate_object_id(session: Session, mailbox_id: int) -> int:
    """Reserve and return a single object id."""
    return allocate_object_ids(session, mailbox_id, 1)[0]


def allocate_change_numbers(session: Session, mailbox_id: int, count: int = 1) -> list[int]:
    """Reserve ``count`` consecutive change numbers and return them.

    Stamp these on folder/item mutations and tombstones; sync tokens are
    high-water marks over these values.
    """
    if count < 1:
        raise ValueError("count must be >= 1")
    new_value = session.execute(
        update(Mailbox)
        .where(Mailbox.id == mailbox_id)
        .values(next_change_number=Mailbox.next_change_number + count)
        .returning(Mailbox.next_change_number)
    ).scalar_one()
    # Every sync-visible mutation allocates a change number, so this is the one place that
    # knows a mailbox is changing: have its commit tell the long-polls (store/changes.py).
    note_mailbox_change(session, mailbox_id)
    # Values allocated are [new_value - count, new_value); the counter is left
    # pointing at the next free number — consistent with allocate_object_ids.
    return list(range(new_value - count, new_value))


def allocate_change_number(session: Session, mailbox_id: int) -> int:
    """Reserve and return the next change number for a mailbox."""
    return allocate_change_numbers(session, mailbox_id, 1)[0]


def current_watermark(session: Session, mailbox_id: int) -> int:
    """Return the highest change number allocated so far (counter minus one).

    Reads the live DB value (not the identity map). Any row with
    ``change_number <= current_watermark(...)`` has been allocated.

    Do NOT use this as the post-sync token: the token a client stores must be
    :attr:`~pyexchangeserver.store.sync.SyncResult.new_watermark` (the change
    number of the last delta actually delivered). ``current_watermark`` is only a
    valid token once the client has already received every change at or below it —
    never at SyncKey=0 / initial-SyncFolderItems priming, where the client has
    received nothing and encoding this value would skip every existing item. Read
    it only inside the same serialized transaction as the delta.
    """
    next_cn = session.execute(
        select(Mailbox.next_change_number).where(Mailbox.id == mailbox_id)
    ).scalar_one()
    return next_cn - 1
