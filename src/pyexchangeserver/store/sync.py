"""The protocol-agnostic sync delta engine.

Both EAS (FolderSync / Sync) and EWS (SyncFolderHierarchy / SyncFolderItems)
reduce to the same query: *"the ordered changes in this scope since an opaque
watermark"*, where the watermark is a change number. This module answers that
over the store's change numbers and tombstones; the protocol layers only map the
result onto WBXML/SOAP and manage the opaque sync tokens.

Classification rule (the reason the schema carries membership change numbers):
a live row is an **Add**/**Create** iff its creation/membership change number is
itself newer than the client's watermark (the client has never seen it here);
otherwise it is a **Change**/**Update**. Tombstones are **Delete**s. Within one
scope, change numbers are unique across live rows and tombstones, so ordering by
change number is deterministic, and the new watermark is the change number of the
last change emitted.
"""

from __future__ import annotations

import enum
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import ColumnElement, Select, and_, func, or_, select, true
from sqlalchemy.orm import Session

from .models import Folder, FolderTombstone, Item, ItemTombstone
from .special_folders import EWS_ONLY_ROLES, ROOT_ROLES, SpecialFolder


class ChangeKind(enum.StrEnum):
    ADD = "add"
    CHANGE = "change"
    DELETE = "delete"
    #: A live item the client's FilterType window no longer holds ([MS-ASCMD] 2.2.3.172): EAS tells
    #: the client to drop its copy, the server keeps the item. Only :func:`sync_folder_items` called
    #: with ``window_member`` produces it.
    SOFT_DELETE = "soft_delete"


@dataclass(slots=True)
class ItemDelta:
    kind: ChangeKind
    mid: int
    change_number: int
    item: Item | None  # None for DELETE


@dataclass(slots=True)
class FolderDelta:
    kind: ChangeKind
    fid: int
    change_number: int
    folder: Folder | None  # None for DELETE


@dataclass(slots=True)
class SyncResult:
    """Generic paged delta result."""

    item_changes: list[ItemDelta]
    folder_changes: list[FolderDelta]
    more_available: bool
    new_watermark: int


@dataclass(frozen=True, slots=True)
class ClassFence:
    """Which message classes a protocol serves out of one kind of folder.

    Two independent rules, both optional:

    * ``never`` -- exact message classes the protocol has no representation for (an EAS Contacts
      collection has no contact group: ``IPM.DistList``);
    * ``only`` -- class roots; when given, a class is served only if it IS a root or lies BELOW
      one (``IPM.Note`` serves ``IPM.Note`` and ``IPM.Note.SMIME`` but not ``IPM.Notebook``). Match
      is case-insensitive, as [MS-ASEMAIL] 2.2.2.49 says of the mail classes. This is the
      positive fence of an EAS e-mail collection: only mail classes, whatever else a mail folder
      happens to hold (a deleted event, contact, task or note sits in Deleted Items).

    The default fence serves everything (EWS passes none). One object drives every reader of a
    folder -- Sync, GetItemEstimate, Ping, Search, Find, ItemOperations -- so they cannot disagree.
    """

    never: tuple[str, ...] = ()
    only: tuple[str, ...] = ()

    def serves(self, message_class: str) -> bool:
        """Whether an item of ``message_class`` is served from a folder under this fence."""
        if message_class in self.never:
            return False
        if not self.only:
            return True
        lowered = message_class.lower()
        return any(lowered == root or lowered.startswith(f"{root}.") for root in self._roots)

    @property
    def _roots(self) -> tuple[str, ...]:
        return tuple(root.lower() for root in self.only)

    def served_sql(self) -> ColumnElement[bool]:
        """:meth:`serves` as a predicate over ``Item.message_class`` (the same rule, in SQL)."""
        rules: list[ColumnElement[bool]] = []
        if self.never:
            rules.append(Item.message_class.not_in(self.never))
        if self.only:
            lowered = func.lower(Item.message_class)
            rules.append(
                or_(
                    *(
                        clause
                        for root in self._roots
                        for clause in (lowered == root, lowered.like(f"{root}.%"))
                    )
                )
            )
        return and_(*rules) if rules else true()

    def __bool__(self) -> bool:
        return bool(self.never or self.only)


#: The fence that serves everything (what EWS reads with).
NO_FENCE = ClassFence()


def _served(fence: ClassFence, watermark: int) -> ColumnElement[bool]:
    """SQL predicate over live rows: hide an item the fence does not serve (unless the client may
    hold it).

    An item of an unserved class whose membership change number is newer than the watermark was
    never sent to this client, so it stays invisible; an older one MAY be on the client (an earlier
    server version served it) and stays in the delta, where :func:`_item_delta` turns it into a
    Delete."""
    return fence.served_sql() | (Item.added_to_folder_cn <= watermark)


def _item_delta(item: Item, watermark: int, fence: ClassFence) -> ItemDelta:
    if not fence.serves(item.message_class):  # _served kept only one the client may hold
        return ItemDelta(
            kind=ChangeKind.DELETE, mid=item.mid, change_number=item.change_number, item=None
        )
    kind = ChangeKind.ADD if item.added_to_folder_cn > watermark else ChangeKind.CHANGE
    return ItemDelta(kind=kind, mid=item.mid, change_number=item.change_number, item=item)


def _newest_item_ids(folder: Folder, include_associated: bool, count: int) -> Select[tuple[int]]:
    """The row ids of the ``count`` most recently received items of ``folder`` (a NULL-date item,
    which delivery never stamped, counts as the newest)."""
    query = select(Item.id).where(Item.folder_id == folder.id)
    if not include_associated:
        query = query.where(Item.is_associated.is_(False))
    return query.order_by(
        Item.date_received.is_(None).desc(), Item.date_received.desc(), Item.mid.desc()
    ).limit(count)


#: Rows a from-scratch window scan reads per query.
_SCAN_CHUNK = 500


def _members_from_scratch(
    session: Session,
    live_q: Select[tuple[Item]],
    want: int,
    window_member: Callable[[Item], bool],
) -> tuple[list[Item], int | None]:
    """The first ``want`` rows of ``live_q`` (ordered by change number) that ``window_member``
    admits, and -- when the scan ran to the end of the rows -- the change number of the last row
    it read, kept or not (``None`` when it stopped at ``want``).

    A window a query cannot express is judged row by row, so a client with nothing yet reads the
    folder in chunks until it has a page of members: the rows the window drops would otherwise
    shorten the page and be read again by the next one."""
    kept: list[Item] = []
    last = 0
    while True:
        rows = session.scalars(live_q.where(Item.change_number > last).limit(_SCAN_CHUNK)).all()
        for item in rows:
            last = item.change_number
            if window_member(item):
                kept.append(item)
                if len(kept) >= want:
                    return kept, None
        if len(rows) < _SCAN_CHUNK:
            return kept, last


def sync_folder_items(
    session: Session,
    folder: Folder,
    watermark: int,
    *,
    max_count: int = 100,
    include_associated: bool = False,
    min_date_received: datetime | None = None,
    newest_cap: int | None = None,
    newest_floor: int | None = None,
    class_fence: ClassFence = NO_FENCE,
    window_member: Callable[[Item], bool] | None = None,
) -> SyncResult:
    """Compute item changes in ``folder`` since ``watermark`` (paged).

    ``min_date_received`` is the EAS FilterType sync-window floor: when set, a
    live item is hidden unless its ``date_received`` is at/after it, but a
    NULL-date item (PIM/imported rows delivery never stamped) is never hidden.
    Tombstones stay unfiltered — ``ItemTombstone`` carries no ``date_received``,
    and a Delete for an out-of-window ServerId the client never held is a
    client-side no-op. EWS SyncFolderItems passes the window of its ``NumberOfDays`` element.

    ``newest_cap`` / ``newest_floor`` are the other two [MS-OXWSSYNC] window elements,
    ``MaximumCount`` and ``MinimumCount``, "from the latest received time": a live item is
    reported only if it is among the ``newest_cap`` most recently received items of the folder,
    and an item among the ``newest_floor`` most recent is reported even when it is older than
    ``min_date_received``. (Both are filters on what is REPORTED: an item that ages out of the
    window later is not retracted with a Delete -- the sync state is a watermark, it does not
    remember what the client holds.)

    ``class_fence`` (see :class:`ClassFence`): items of a class it does not serve are never sent
    as an Add/Change; one the client may already hold is sent as a Delete instead, so the blank
    contact an earlier server version served for a contact group -- or the ghost mail it served
    for an event deleted into Deleted Items -- goes away. EWS passes none.

    ``window_member`` is the sync window of a collection whose window is not a floor on
    ``date_received`` (Calendar and Tasks FilterType, see ``eas/syncwindow.py``): an item for
    which it says False is outside the client's window. Seen from a client that has nothing yet
    (``watermark`` 0) it is simply not there; seen from one that may hold it, a change to it is a
    :attr:`ChangeKind.SOFT_DELETE` -- the item may have just LEFT the window by being edited (an
    appointment moved into the past, a task completed), which no other signal tells the client,
    and a client that never held it is told to drop what it does not have, which costs it nothing.
    A from-scratch read that drops items still moves the watermark past all it looked at, so the
    skipped rows are neither read again nor counted again.
    """
    if max_count < 1:
        raise ValueError("max_count must be >= 1")

    live_q = (
        select(Item)
        .where(Item.folder_id == folder.id, Item.change_number > watermark)
        .order_by(Item.change_number)
    )
    if not include_associated:
        live_q = live_q.where(Item.is_associated.is_(False))
    if min_date_received is not None:
        in_window = (Item.date_received.is_(None)) | (Item.date_received >= min_date_received)
        if newest_floor:
            in_window = in_window | Item.id.in_(
                _newest_item_ids(folder, include_associated, newest_floor)
            )
        live_q = live_q.where(in_window)
    if newest_cap:
        live_q = live_q.where(Item.id.in_(_newest_item_ids(folder, include_associated, newest_cap)))
    if class_fence:
        live_q = live_q.where(_served(class_fence, watermark))
    scanned_to: int | None = None  # how far a from-scratch window scan read, when it did
    if window_member is not None and watermark == 0:
        live, scanned_to = _members_from_scratch(session, live_q, max_count + 1, window_member)
    else:
        live = session.scalars(live_q.limit(max_count + 1)).all()

    tomb_base = select(ItemTombstone).where(
        ItemTombstone.mailbox_id == folder.mailbox_id,
        ItemTombstone.folder_fid == folder.fid,
        ItemTombstone.change_number > watermark,
    )
    if not include_associated:
        # Symmetric with the live query: a normal-scope sync must not surface
        # deletes of associated (FAI) items the client never saw as Adds.
        tomb_base = tomb_base.where(ItemTombstone.is_associated.is_(False))
    tomb_q = tomb_base.order_by(ItemTombstone.change_number)
    tombs = session.scalars(tomb_q.limit(max_count + 1)).all()

    def deltas(live_rows: Sequence[Item], tomb_rows: Sequence[ItemTombstone]) -> list[ItemDelta]:
        out = [_item_delta(item, watermark, class_fence) for item in live_rows]
        if window_member is not None:
            for delta in out:
                if (
                    delta.kind in (ChangeKind.ADD, ChangeKind.CHANGE)
                    and delta.item is not None
                    and not window_member(delta.item)
                ):
                    delta.kind = ChangeKind.SOFT_DELETE
        out += [
            ItemDelta(kind=ChangeKind.DELETE, mid=t.mid, change_number=t.change_number, item=None)
            for t in tomb_rows
        ]
        return out

    merged = deltas(live, tombs)
    merged.sort(key=lambda d: d.change_number)

    more = len(merged) > max_count
    page = merged[:max_count]
    if more and merged[max_count].change_number == merged[max_count - 1].change_number:
        # The page would end between two changes that share a change number (a move into the
        # folder it is already in stamps the old id's tombstone and the new row with one). The
        # watermark is a change number and the next page reads strictly above it, so whatever of
        # the pair is cut off here would be lost for good. The page therefore ends BEFORE the
        # group (it is the next page's first), and so never runs over ``max_count``.
        edge = merged[max_count - 1].change_number
        page = [d for d in merged if d.change_number < edge]
        if not page:
            # The group starts the page and is itself larger than it: taken whole, the one case
            # a page may run over.
            group_live = session.scalars(live_q.where(Item.change_number == edge)).all()
            if window_member is not None and watermark == 0:
                group_live = [item for item in group_live if window_member(item)]
            group_tombs = session.scalars(tomb_q.where(ItemTombstone.change_number == edge)).all()
            page = deltas(group_live, group_tombs)
            later_live = session.scalars(live_q.where(Item.change_number > edge).limit(1)).first()
            later_tomb = session.scalars(
                tomb_q.where(ItemTombstone.change_number > edge).limit(1)
            ).first()
            more = later_live is not None or later_tomb is not None
    new_watermark = page[-1].change_number if page else watermark
    if scanned_to is not None and not more:
        # Everything after the watermark was read and what the window does not hold was dropped:
        # the client is up to date as far as the scan went, not just as far as the last item kept.
        new_watermark = max(new_watermark, scanned_to)
    return SyncResult(
        item_changes=page, folder_changes=[], more_available=more, new_watermark=new_watermark
    )


def count_folder_changes(
    session: Session,
    folder: Folder,
    watermark: int,
    *,
    include_associated: bool = False,
    min_date_received: datetime | None = None,
    class_fence: ClassFence = NO_FENCE,
    window_member: Callable[[Item], bool] | None = None,
) -> int:
    """Count item changes (live + tombstones) in a folder since ``watermark``.

    Backs GetItemEstimate and Ping without loading item rows. A client at
    watermark 0 has never seen any item, so a sync can only ever send it
    Add/Change — tombstones are not changes for it and are excluded, matching
    the delete-masking the EAS Sync handler applies to a from-scratch delta
    (a folder holding only tombstones would otherwise pin Ping at Status 2:
    MSASCMD_S11_TC08 re-syncs and re-Pings expecting the changes to clear).

    ``min_date_received`` mirrors :func:`sync_folder_items`: the FilterType
    window floors the LIVE count only (NULL-date items always count), so a Ping
    on a filtered collection does not wake on an out-of-window change the client
    would never receive. Tombstones stay unfiltered, so an out-of-window delete
    still wakes and converges.

    ``class_fence`` counts what :func:`sync_folder_items` would send: nothing for an item of a
    class the client was never told about, one Delete for one it may hold (a from-scratch
    client, watermark 0, holds none).

    ``window_member`` (see :func:`sync_folder_items`) narrows only the count for a client with
    nothing yet, which is sent the members alone; a client that may hold an item is told of every
    change to it, in the window or out of it.
    """
    if window_member is not None and watermark == 0:
        return _count_members_from_scratch(
            session, folder, include_associated, class_fence, window_member
        )
    live_q = select(func.count()).where(Item.folder_id == folder.id, Item.change_number > watermark)
    if not include_associated:
        live_q = live_q.where(Item.is_associated.is_(False))
    if min_date_received is not None:
        live_q = live_q.where(
            (Item.date_received.is_(None)) | (Item.date_received >= min_date_received)
        )
    if class_fence:
        live_q = live_q.where(_served(class_fence, watermark))
    live = session.scalar(live_q) or 0
    if watermark == 0:
        return live
    tomb_q = select(func.count()).where(
        ItemTombstone.mailbox_id == folder.mailbox_id,
        ItemTombstone.folder_fid == folder.fid,
        ItemTombstone.change_number > watermark,
    )
    if not include_associated:
        tomb_q = tomb_q.where(ItemTombstone.is_associated.is_(False))
    tombs = session.scalar(tomb_q) or 0
    return live + tombs


def _count_members_from_scratch(
    session: Session,
    folder: Folder,
    include_associated: bool,
    class_fence: ClassFence,
    window_member: Callable[[Item], bool],
) -> int:
    """How many live items of ``folder`` the window holds (what a client with nothing is sent)."""
    query = select(Item).where(Item.folder_id == folder.id)
    if not include_associated:
        query = query.where(Item.is_associated.is_(False))
    if class_fence:
        query = query.where(class_fence.served_sql())
    return sum(1 for item in session.scalars(query).all() if window_member(item))


def _root_role_values() -> list[str]:
    return [role.value for role in ROOT_ROLES]


def fids_below(session: Session, mailbox_id: int, parent_fid: int) -> list[int]:
    """The fids of every folder in the subtree under ``parent_fid`` -- its descendants, NOT the
    folder itself -- parents before children (breadth-first, ``fid`` order within a level).

    One light query for the mailbox's ``(fid, parent_fid)`` pairs, walked in memory: a hierarchy
    is tens of rows, and the walk guards against a ``parent_fid`` cycle (which
    :func:`~.service.move_folder` refuses to create, but a damaged database must not hang a sync).
    """
    children: dict[int, list[int]] = {}
    for fid, parent in session.execute(
        select(Folder.fid, Folder.parent_fid)
        .where(Folder.mailbox_id == mailbox_id)
        .order_by(Folder.fid)
    ).tuples():
        if parent is not None:
            children.setdefault(parent, []).append(fid)
    result: list[int] = []
    seen = {parent_fid}
    frontier = [parent_fid]
    while frontier:
        layer = [c for fid in frontier for c in children.get(fid, ()) if c not in seen]
        seen.update(layer)
        result.extend(layer)
        frontier = layer
    return result


def folders_below(session: Session, mailbox_id: int, parent_fid: int) -> list[Folder]:
    """The folders under ``parent_fid`` (see :func:`fids_below`), parents before children."""
    fids = fids_below(session, mailbox_id, parent_fid)
    if not fids:
        return []
    rows = {
        f.fid: f
        for f in session.scalars(
            select(Folder).where(Folder.mailbox_id == mailbox_id, Folder.fid.in_(fids))
        )
    }
    return [rows[fid] for fid in fids]


def sync_hierarchy(
    session: Session,
    mailbox_id: int,
    watermark: int,
    *,
    max_count: int | None = None,
    include_search_root: bool = False,
    include_ews_only: bool = False,
    scope_fid: int | None = None,
) -> SyncResult:
    """Compute folder-hierarchy changes in a mailbox since ``watermark``.

    The watermark engine: EAS FolderSync and the EAS Ping hierarchy check (which have only a
    change-number SyncKey). EWS SyncFolderHierarchy needs the exact membership of its scope and
    uses :func:`sync_hierarchy_below` instead.

    The two root rows (the mailbox root and the IPM root, :data:`ROOT_ROLES`) are never syncable
    folders and are always excluded. The Search Folders root ("Finder") is a non-IPM system
    folder that Exchange hides from ActiveSync: it is excluded by default (so EAS FolderSync
    and the EAS Ping hierarchy-change check never see it) and included only when
    ``include_search_root=True``. The other EAS-hidden folders
    (:data:`~pyexchangeserver.store.special_folders.EWS_ONLY_ROLES`, today the Journal, which
    exists only once its owner has asked for it) follow the same rule under
    ``include_ews_only=True``. ``max_count=None`` returns all changes
    (FolderSync does not page the way Sync does).

    ``scope_fid`` restricts the view to the subtree below that folder -- EAS passes the IPM
    root, so a folder outside the IPM subtree (anything under the mailbox root or the Finder)
    is never listed. A folder that has been changed since ``watermark`` but is not in the scope
    now, though it existed at ``watermark`` (moved out of the subtree), is reported as a Delete;
    a Delete of a folder the client never held is a client-side no-op. Roles this call hides
    (the Finder, the Journal, the roots) are never reported either way: no EAS client ever held
    them, so moving the Finder under the mailbox root costs a device nothing.
    """
    fetch = None if max_count is None else max_count + 1

    live_q = (
        select(Folder)
        .where(
            Folder.mailbox_id == mailbox_id,
            Folder.change_number > watermark,
            (Folder.special_role.is_(None)) | (Folder.special_role.not_in(_root_role_values())),
        )
        .order_by(Folder.change_number)
    )
    hidden = {
        role.value
        for role in EWS_ONLY_ROLES
        if not (
            include_search_root if role is SpecialFolder.SEARCH_FOLDERS_ROOT else include_ews_only
        )
    }
    if hidden:
        live_q = live_q.where(
            (Folder.special_role.is_(None)) | (Folder.special_role.not_in(hidden))
        )
    outside_q = None
    if scope_fid is not None:
        in_scope = fids_below(session, mailbox_id, scope_fid)
        outside_q = live_q.where(Folder.fid.not_in(in_scope), Folder.created_cn <= watermark)
        live_q = live_q.where(Folder.fid.in_(in_scope))
    tomb_q = (
        select(FolderTombstone)
        .where(
            FolderTombstone.mailbox_id == mailbox_id,
            FolderTombstone.change_number > watermark,
        )
        .order_by(FolderTombstone.change_number)
    )
    if fetch is not None:
        live_q = live_q.limit(fetch)
        tomb_q = tomb_q.limit(fetch)
        if outside_q is not None:
            outside_q = outside_q.limit(fetch)

    live = session.scalars(live_q).all()
    tombs = session.scalars(tomb_q).all()
    left = session.scalars(outside_q).all() if outside_q is not None else []

    merged: list[FolderDelta] = [
        FolderDelta(
            kind=ChangeKind.ADD if f.created_cn > watermark else ChangeKind.CHANGE,
            fid=f.fid,
            change_number=f.change_number,
            folder=f,
        )
        for f in live
    ]
    merged += [
        FolderDelta(kind=ChangeKind.DELETE, fid=t.fid, change_number=t.change_number, folder=None)
        for t in tombs
    ]
    merged += [
        FolderDelta(kind=ChangeKind.DELETE, fid=f.fid, change_number=f.change_number, folder=None)
        for f in left
    ]
    merged.sort(key=lambda d: d.change_number)

    if max_count is None:
        page, more = merged, False
    else:
        page, more = merged[:max_count], len(merged) > max_count
    new_watermark = page[-1].change_number if page else watermark
    return SyncResult(
        item_changes=[], folder_changes=page, more_available=more, new_watermark=new_watermark
    )


@dataclass(slots=True)
class HierarchyBelow:
    """The result of :func:`sync_hierarchy_below`."""

    folder_changes: list[FolderDelta]
    #: The watermark for the next sync: the highest change number delivered (or the input one).
    new_watermark: int
    #: The fids below the scope folder NOW -- what the client holds once it applies the changes,
    #: and so what the next SyncState must carry.
    members: frozenset[int]


def implied_flat_members(session: Session, mailbox_id: int, watermark: int) -> frozenset[int]:
    """The folders a client holding a pre-scoping ``s1`` hierarchy SyncState already has.

    Before SyncFolderHierarchy honoured ``SyncFolderId`` it always synced the whole mailbox
    except the IPM root row, and its SyncState carried only a watermark. The folders such a
    client holds are the ones that existed at the watermark and still do (``created_cn`` at or
    below it) plus the ones deleted since (their tombstone is a Delete the client may need).
    """
    held = set(
        session.scalars(
            select(Folder.fid).where(
                Folder.mailbox_id == mailbox_id,
                Folder.created_cn <= watermark,
                (Folder.special_role.is_(None)) | (Folder.special_role.not_in(_root_role_values())),
            )
        )
    )
    held.update(
        session.scalars(
            select(FolderTombstone.fid).where(
                FolderTombstone.mailbox_id == mailbox_id,
                FolderTombstone.change_number > watermark,
            )
        )
    )
    return frozenset(held)


def sync_hierarchy_below(
    session: Session,
    scope: Folder,
    *,
    known: Collection[int],
    watermark: int,
    readable: Callable[[Folder], bool] | None = None,
) -> HierarchyBelow:
    """EWS SyncFolderHierarchy: the changes below ``scope`` for a client that holds ``known``.

    ``scope`` is the folder whose descendants are synced ([MS-OXWSSYNC] 3.1.4.1.3.6
    ``SyncFolderId``, "the target folder for the operation"; the folder itself is not part of
    its own hierarchy). ``known`` is the set of fids the client was last told about in this
    scope (empty to prime) and ``watermark`` the highest change number it has seen. Against
    the folders below the scope now:

    * a folder the client does not hold -> **Create** (new, or moved into the scope, or the
      descendant of a subtree moved into it);
    * a folder it holds, still below, changed since the watermark -> **Update**;
    * a folder it holds that is no longer below the scope -> **Delete** (deleted, moved out,
      or the descendant of a subtree moved out). The ChangeKey is its tombstone's change number
      if it was deleted, else its current one.

    Membership, not the change number alone, decides Create/Delete because a subtree move
    reparents only the top folder: its descendants' change numbers do not move.
    ``readable`` filters the folders a delegate may not read (a scope in another mailbox).
    """
    mailbox_id = scope.mailbox_id
    below = folders_below(session, mailbox_id, scope.fid)
    if readable is not None:
        below = [f for f in below if readable(f)]
    now = {f.fid: f for f in below}

    changes: list[FolderDelta] = []
    for folder in below:
        if folder.fid not in known:
            changes.append(FolderDelta(ChangeKind.ADD, folder.fid, folder.change_number, folder))
        elif folder.change_number > watermark:
            changes.append(FolderDelta(ChangeKind.CHANGE, folder.fid, folder.change_number, folder))
    gone = sorted(fid for fid in known if fid not in now)
    tombstoned: dict[int, int] = {}
    moved_out: dict[int, int] = {}
    if gone:
        tombstoned = dict(
            session.execute(
                select(FolderTombstone.fid, func.max(FolderTombstone.change_number))
                .where(FolderTombstone.mailbox_id == mailbox_id, FolderTombstone.fid.in_(gone))
                .group_by(FolderTombstone.fid)
            )
            .tuples()
            .all()
        )
        moved_out = dict(
            session.execute(
                select(Folder.fid, Folder.change_number).where(
                    Folder.mailbox_id == mailbox_id, Folder.fid.in_(gone)
                )
            )
            .tuples()
            .all()
        )
    for fid in gone:
        change_number = tombstoned.get(fid, moved_out.get(fid, watermark))
        changes.append(FolderDelta(ChangeKind.DELETE, fid, change_number, None))
    changes.sort(key=lambda d: d.change_number)
    new_watermark = max([watermark, *(d.change_number for d in changes)])
    return HierarchyBelow(changes, new_watermark, frozenset(now))
