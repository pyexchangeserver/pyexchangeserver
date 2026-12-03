"""What each device holds, per collection (the ``sync_held`` table, as Exchange's sync state does).

The EAS sync state is a watermark plus the window boundary; neither records which ServerIds the
device has been given. Everything that depends on that -- Add versus Change, a SoftDelete only for
what the device holds, a Delete only for what it holds, a backfill of exactly what it lacks -- was
inferred. This module keeps the fact instead.

**Follows the acknowledgement.** The server mints a SyncKey per response; a client that never got
the response presents the previous key again (``prev_sync_key``), and the delta is recomputed from
that key's watermark. The held set rolls back with it: every change made by the response minting
key ``K`` is written *pending* (``added_key`` / ``removed_key`` = ``K``), and the next request
resolves it by the key it presents:

* the current key (``K``): the client has the response, so the pending rows are committed;
* the previous key: the response was lost, so the pending rows are undone (an added row
  disappears, a removed row is held again);
* neither (a backup-restored device, a stale key): nothing can be trusted, so the collection is
  untracked and re-seeded exactly as an existing device is on its first Sync.

**Follows the key generation.** The pending rows belong to the CURRENT key, and the record is only
as good as the code that kept it: a release that advances ``sync_key`` without writing
``sync_held`` (the one before this table existed, after a rollback) leaves rows that miss
everything delivered meanwhile, yet the next Sync presents the current key and would trust them.
``SyncState.held_key`` names the key the rows were last written for; unless it is the current
``sync_key`` the record is of another generation and is treated as unknown (untracked, re-seeded).

**Handed out outside Sync.** A ServerId the device is given by MoveItems (``DstMsgId``) is held
from that moment, whatever Sync later sends for it (:func:`hold`).

**Seeding.** A collection with no record (a device that predates the table) is seeded on its first
Sync with exactly what the watermark logic already assumed it holds: the items whose membership
change number is at or below the presented watermark and which lie at or after the window boundary
the key reflects. Behaviour at switch-over is therefore unchanged. A collection primed from
SyncKey 0 is tracked from the start (empty, then exact).
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from datetime import datetime

from sqlalchemy import Select, delete, select, update
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.orm import Session

from ..store.models import Folder, Item, SyncHeld, SyncState
from .syncwindow import PimWindow

_CHUNK = 500


def held_subquery(state: SyncState) -> Select[tuple[int]]:
    """The held mids of one collection, as a subquery for ``Item.mid IN (...)``."""
    return select(SyncHeld.mid).where(SyncHeld.sync_state_id == state.id)


def held_mids(session: Session, state: SyncState) -> set[int]:
    return set(session.scalars(held_subquery(state)))


def clear(session: Session, state: SyncState) -> None:
    session.execute(delete(SyncHeld).where(SyncHeld.sync_state_id == state.id))
    session.expire(state, ["held"])


def begin_tracking(session: Session, state: SyncState, new_key: str) -> None:
    """A SyncKey 0 (re)start that minted ``new_key``: the device holds nothing, and from here the
    record is exact."""
    clear(session, state)
    state.held_tracked = True
    state.held_key = new_key


def resolve(session: Session, state: SyncState, presented: str) -> bool:
    """Settle the pending rows by the SyncKey the client presents. False = the record cannot be
    trusted for it (the key is neither minted generation, or the rows were not written for the
    current key): the collection was untracked and cleared (the caller re-seeds)."""
    where = SyncHeld.sync_state_id == state.id
    if state.held_key is None or state.held_key != state.sync_key:
        # Rows left by code that moved the key on without recording (see the module doc), or by a
        # row that predates ``held_key``: of an unknown generation, whichever key is presented.
        clear(session, state)
        state.held_tracked = False
        return False
    if presented == state.sync_key:
        session.execute(delete(SyncHeld).where(where, SyncHeld.removed_key.is_not(None)))
        session.execute(
            update(SyncHeld).where(where, SyncHeld.added_key.is_not(None)).values(added_key=None)
        )
        return True
    if state.prev_sync_key is not None and presented == state.prev_sync_key:
        session.execute(delete(SyncHeld).where(where, SyncHeld.added_key.is_not(None)))
        session.execute(
            update(SyncHeld)
            .where(where, SyncHeld.removed_key.is_not(None))
            .values(removed_key=None)
        )
        return True
    clear(session, state)
    state.held_tracked = False
    return False


def hold(session: Session, state: SyncState, mids: Iterable[int]) -> None:
    """Record, as held and acknowledged, ServerIds the device was given outside a Sync response
    (a MoveItems ``DstMsgId``: the device moved the item itself). Idempotent, like
    :func:`record`."""
    for chunk in _chunks(mids):
        session.execute(
            insert(SyncHeld)
            .values([{"sync_state_id": state.id, "mid": mid} for mid in chunk])
            .on_conflict_do_update(
                index_elements=[SyncHeld.sync_state_id, SyncHeld.mid],
                set_={"added_key": None, "removed_key": None},
            )
        )
    session.flush()


def seed(
    session: Session,
    state: SyncState,
    folder: Folder,
    watermark: int,
    boundary: datetime | None,
    cutoff: datetime | None,
    pim: PimWindow | None,
    key: str | None = None,
) -> None:
    """Seed an untracked collection with what the watermark logic assumes the device holds.

    That is an item whose membership change number is at or below the presented ``watermark`` and
    which lies at or after the window ``boundary`` the key reflects (absent = unbounded), plus
    what the boundary engine would age out whatever its change number (an item in
    ``[boundary, cutoff)``: it is the engine that assumes the device holds it). ``key`` is the
    SyncKey the rows are reconstructed at (the one presented; default the current key)."""
    clear(session, state)
    query = select(Item).where(Item.folder_id == folder.id, Item.is_associated.is_(False))
    if pim is not None:
        mids = []
        for item in session.scalars(query):
            horizon = pim.horizon(item)
            if horizon is not None and boundary is not None and horizon < boundary:
                continue  # before the boundary: not on the device (a widen re-Adds it)
            if item.added_to_folder_cn <= watermark or (
                cutoff is not None and horizon is not None and horizon < cutoff
            ):
                mids.append(item.mid)
    else:
        if boundary is not None:
            query = query.where(Item.date_received.is_(None) | (Item.date_received >= boundary))
        member = Item.added_to_folder_cn <= watermark
        if cutoff is not None:
            member = member | (Item.date_received.is_not(None) & (Item.date_received < cutoff))
        mids = list(session.scalars(query.where(member).with_only_columns(Item.mid)))
    for chunk in _chunks(mids):
        session.execute(
            insert(SyncHeld)
            .values([{"sync_state_id": state.id, "mid": mid} for mid in chunk])
            .on_conflict_do_nothing(index_elements=[SyncHeld.sync_state_id, SyncHeld.mid])
        )
    state.held_tracked = True
    state.held_key = state.sync_key if key is None else key
    session.flush()


def _chunks(mids: Iterable[int]) -> Iterator[list[int]]:
    ordered = sorted(set(mids))
    for start in range(0, len(ordered), _CHUNK):
        yield ordered[start : start + _CHUNK]


def record(
    session: Session,
    state: SyncState,
    new_key: str,
    *,
    added: Iterable[int] = (),
    removed: Iterable[int] = (),
) -> None:
    """Write the changes of the response that mints ``new_key`` as pending (see the module doc).

    Every write is a Core statement and idempotent: two overlapping Syncs of one collection, or a
    seeded row followed by a re-add, never raise on the ``(sync_state_id, mid)`` key. A re-add
    keeps the row's ``added_key`` and cancels a pending removal; a removal of a row added by an
    unacknowledged response deletes it, any other removal marks it. ``new_key`` is also the
    generation the rows are now written for (``SyncState.held_key``)."""
    state.held_key = new_key
    added_set = set(added)
    removed_set = set(removed) - added_set
    where = SyncHeld.sync_state_id == state.id
    for chunk in _chunks(added_set):
        session.execute(
            insert(SyncHeld)
            .values(
                [{"sync_state_id": state.id, "mid": mid, "added_key": new_key} for mid in chunk]
            )
            .on_conflict_do_update(
                index_elements=[SyncHeld.sync_state_id, SyncHeld.mid],
                set_={"removed_key": None},
            )
        )
    for chunk in _chunks(removed_set):
        session.execute(
            delete(SyncHeld).where(where, SyncHeld.mid.in_(chunk), SyncHeld.added_key.is_not(None))
        )
        session.execute(
            update(SyncHeld).where(where, SyncHeld.mid.in_(chunk)).values(removed_key=new_key)
        )
    session.flush()
