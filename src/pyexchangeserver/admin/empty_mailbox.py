"""``pyexchange-admin empty-mailbox`` -- remove everything a mailbox holds up to a cut-off instant.

For a test mailbox that becomes a real one: every item CREATED on the server before ``--before``
is deleted, in every folder (default, hidden, system and user-made), together with what hangs off
it; user folders created before the cut-off that end up empty go too. Items created after the
cut-off (the real mail that arrives while this runs) are never touched.

Why ``Item.created_at``: it is stamped by this server when the row is first written and never
changes (a move, a flag or an edit moves ``updated_at`` / ``change_number`` instead).
``date_received`` and ``date_sent`` are the SENDER's claim (a backdated or future-dated header must
not decide what survives), and ``change_number`` moves on every edit.

Deleted, per item: ``item_property``, ``recipient`` and ``attachment`` (the rows the ORM cascades
on), and the server-side records that name the item by its mid: ``item_tombstone`` and
``sync_client_add`` (this mailbox's devices). For each removed user folder: ``folder_permission``
and the EAS ``sync_state`` row of each device for it. Also this mailbox's ``outbound_message`` rows
still QUEUED, or COMPOSING (a rule's forward that no one composed yet: the item it forwards is
removed here), and created before the cut-off (stale test sends); SENDING, SENT and FAILED rows are
kept (an in-flight send, and the send-dedupe records).

NEVER touched: the user row, password, aliases, the default and system folders, devices, delegates,
folder permissions, OOF settings, inbox rules, other mailboxes (a meeting shared with another local
mailbox is a different row there), the change-number and object-id allocators, folder tombstones.
The dry run reports the counts of devices / delegates / permissions / rules / OOF so the operator
can decide about them.

SENDS NOTHING: the rows are deleted at the store level, not through EWS DeleteItem or EAS Sync
Delete, so there is no cancellation, NDR, read or "deleted without being read" receipt, and no
notification to any other user.

Clients: the last step rolls the mailbox's sync epoch exactly as ``reset-sync`` does
(:func:`~pyexchangeserver.store.epoch.roll_sync_epoch`), so every EAS and EWS client starts
over cleanly. The deletions leave no tombstones (the epoch roll makes them redundant); between the
first batch and the final step a client that syncs sees the mailbox partly emptied, which the roll
then corrects. A held Ping / streaming subscription lives in the server process and is not
signalled from here: it notices at its next poll and answers with the epoch error, as after
``reset-sync``.

Locking: the work is cut into short ``BEGIN IMMEDIATE`` transactions (``--batch-size`` items each),
so the live server's writes wait for a fraction of a second. The store keeps no per-folder counters
(unread / total / size are computed from the rows), so nothing needs recomputing. Dry run unless
``--apply``; a second ``--apply`` finds nothing and rolls nothing.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session, sessionmaker

from ..store import (
    Attachment,
    DelegateGrant,
    Device,
    Folder,
    FolderPermission,
    InboxRule,
    Item,
    ItemProperty,
    ItemTombstone,
    Mailbox,
    OofSettings,
    OutboundMessage,
    OutboundState,
    Recipient,
    SyncClientAdd,
    SyncState,
    roll_sync_epoch,
    session_scope,
)

DEFAULT_BATCH_SIZE = 100
KINDS = ("mail", "calendar", "contacts", "tasks", "notes", "journal", "other")
#: The outbound states of a send that nothing has taken yet, which a stale one is removed from.
_STALE_STATES = (OutboundState.QUEUED, OutboundState.COMPOSING, OutboundState.SCHEDULED)

_KIND_PREFIXES: tuple[tuple[str, str], ...] = (
    ("IPM.Appointment", "calendar"),
    ("IPM.Contact", "contacts"),
    ("IPM.DistList", "contacts"),
    ("IPM.Task", "tasks"),
    ("IPM.StickyNote", "notes"),
    ("IPM.Activity", "journal"),
    ("IPM.Note", "mail"),
    ("IPM.Schedule", "mail"),
    ("IPM.Post", "mail"),
    ("IPM.Recall", "mail"),
    ("REPORT.", "mail"),
)


def item_kind(message_class: str, is_associated: bool) -> str:
    """The kind an item counts under. Hidden (associated) items are configuration: ``other``."""
    if is_associated:
        return "other"
    for prefix, kind in _KIND_PREFIXES:
        if message_class.startswith(prefix):
            return kind
    return "other"


@dataclass(slots=True)
class Plan:
    """What a run would remove / keep (counts only; never any content)."""

    #: (folder display path, kind) -> items to remove
    items: Counter[tuple[str, str]] = field(default_factory=Counter)
    #: item rows' ids, in id order
    item_ids: list[int] = field(default_factory=list)
    #: ids of the user folders to remove (empty after the cut, created before it)
    folder_ids: list[int] = field(default_factory=list)
    folder_paths: list[str] = field(default_factory=list)
    queued_outbound: int = 0
    kept: Counter[str] = field(default_factory=Counter)
    survivors: int = 0


@dataclass(slots=True)
class Result:
    removed_items: int = 0
    removed_folders: int = 0
    removed_outbound: int = 0
    old_epoch: str | None = None
    new_epoch: str | None = None


def _folder_paths(folders: Sequence[Folder]) -> dict[int, str]:
    """folder.id -> display path (``Inbox/Sub``); the roots read ``(root)`` / ``(mailbox root)``."""
    by_fid = {f.fid: f for f in folders}
    paths: dict[int, str] = {}
    for folder in folders:
        parts: list[str] = []
        cur: Folder | None = folder
        seen: set[int] = set()
        while cur is not None and cur.fid not in seen:
            seen.add(cur.fid)
            role = cur.special_role
            if role in ("mailboxroot", "root"):
                if cur is folder:  # a root names itself; for any other folder it is just the base
                    parts.append("(mailbox root)" if role == "mailboxroot" else "(root)")
            else:
                parts.append(cur.display_name or f"fid {cur.fid}")
            cur = by_fid.get(cur.parent_fid) if cur.parent_fid is not None else None
        paths[folder.id] = "/".join(reversed(parts))
    return paths


def plan_empty(session: Session, mailbox_id: int, before: datetime) -> Plan:
    """Work out what an ``empty-mailbox`` run removes (read only)."""
    plan = Plan()
    folders = list(session.scalars(select(Folder).where(Folder.mailbox_id == mailbox_id)))
    paths = _folder_paths(folders)
    rows = session.execute(
        select(Item.id, Item.folder_id, Item.message_class, Item.is_associated)
        .where(Item.mailbox_id == mailbox_id, Item.created_at < before)
        .order_by(Item.id)
    ).all()
    gone_by_folder: Counter[int] = Counter()
    for item_id, folder_id, message_class, associated in rows:
        plan.item_ids.append(item_id)
        gone_by_folder[folder_id] += 1
        plan.items[
            (paths.get(folder_id, f"folder {folder_id}"), item_kind(message_class, associated))
        ] += 1
    total_by_folder: dict[int, int] = {
        row[0]: row[1]
        for row in session.execute(
            select(Item.folder_id, func.count())
            .where(Item.mailbox_id == mailbox_id)
            .group_by(Item.folder_id)
        )
    }
    plan.survivors = sum(total_by_folder.values()) - len(plan.item_ids)

    # User folders (no special role) created before the cut-off that hold no surviving item and
    # no surviving subfolder: a fixed point, since removing a leaf can empty its parent.
    doomed: set[int] = set()
    user_folders = [f for f in folders if f.special_role is None]
    changed = True
    while changed:
        changed = False
        for f in user_folders:
            if f.id in doomed or f.created_at >= before:
                continue
            if total_by_folder.get(f.id, 0) - gone_by_folder.get(f.id, 0) > 0:
                continue
            if any(c.parent_fid == f.fid and c.id not in doomed for c in folders):
                continue
            doomed.add(f.id)
            changed = True
    plan.folder_ids = sorted(doomed, key=lambda i: -len(paths[i]))  # deepest first
    plan.folder_paths = [paths[i] for i in plan.folder_ids]

    plan.queued_outbound = (
        session.scalar(
            select(func.count())
            .select_from(OutboundMessage)
            .where(
                OutboundMessage.mailbox_id == mailbox_id,
                OutboundMessage.state.in_(_STALE_STATES),
                OutboundMessage.created_at < before,
            )
        )
        or 0
    )
    owner = session.get(Mailbox, mailbox_id)
    assert owner is not None
    uid = owner.owner_user_id
    plan.kept["devices"] = (
        session.scalar(select(func.count()).select_from(Device).where(Device.user_id == uid)) or 0
    )
    plan.kept["delegates"] = (
        session.scalar(
            select(func.count())
            .select_from(DelegateGrant)
            .where(DelegateGrant.grantor_mailbox_id == mailbox_id)
        )
        or 0
    )
    plan.kept["folder permissions"] = (
        session.scalar(
            select(func.count())
            .select_from(FolderPermission)
            .join(Folder, Folder.id == FolderPermission.folder_id)
            .where(Folder.mailbox_id == mailbox_id)
        )
        or 0
    )
    plan.kept["inbox rules"] = (
        session.scalar(
            select(func.count()).select_from(InboxRule).where(InboxRule.mailbox_id == mailbox_id)
        )
        or 0
    )
    plan.kept["OOF settings"] = (
        session.scalar(
            select(func.count()).select_from(OofSettings).where(OofSettings.user_id == uid)
        )
        or 0
    )
    plan.kept["default/system folders"] = len(folders) - len(user_folders)
    plan.kept["other outbound rows (sending/sent/failed/after cut-off)"] = (
        session.scalar(
            select(func.count())
            .select_from(OutboundMessage)
            .where(OutboundMessage.mailbox_id == mailbox_id)
        )
        or 0
    ) - plan.queued_outbound
    return plan


def summary_lines(plan: Plan, *, apply: bool) -> list[str]:
    lines: list[str] = []
    verb = "removed" if apply else "would remove"
    by_path: dict[str, Counter[str]] = {}
    for (path, kind), n in plan.items.items():
        by_path.setdefault(path, Counter())[kind] += n
    for path in sorted(by_path):
        parts = ", ".join(f"{k} {by_path[path][k]}" for k in KINDS if by_path[path][k])
        lines.append(f"  {path}: {parts}")
    totals = Counter()
    for (_p, kind), n in plan.items.items():
        totals[kind] += n
    lines.append(
        f"{verb} {len(plan.item_ids)} item(s): "
        + (", ".join(f"{k} {totals[k]}" for k in KINDS if totals[k]) or "none")
    )
    lines.append(f"{verb} {len(plan.folder_ids)} empty user folder(s):")
    lines.extend(f"  {p}" for p in plan.folder_paths)
    lines.append(
        f"{verb} {plan.queued_outbound} queued outbound message(s) created before the cut-off"
    )
    lines.append(f"items kept (created at or after the cut-off): {plan.survivors}")
    lines.append("not touched (counts): " + ", ".join(f"{k} {v}" for k, v in plan.kept.items()))
    lines.append(
        "not touched: the user row, password and aliases; nothing is sent (no cancellations, "
        "NDRs or receipts); other mailboxes"
    )
    return lines


def empty_mailbox(
    factory: sessionmaker[Session],
    mailbox_id: int,
    before: datetime,
    *,
    batch_size: int = DEFAULT_BATCH_SIZE,
    progress: Callable[[str], None] | None = None,
) -> Result:
    """Remove the planned items, folders and queued sends, then roll the epoch (apply mode)."""
    say = progress or (lambda _m: None)
    result = Result()
    with session_scope(factory) as session:
        plan = plan_empty(session, mailbox_id, before)
        mailbox = session.get(Mailbox, mailbox_id)
        assert mailbox is not None
        user_id = mailbox.owner_user_id
        device_ids = list(session.scalars(select(Device.id).where(Device.user_id == user_id)))
        mid_of: dict[int, int] = {
            row[0]: row[1]
            for row in session.execute(
                select(Item.id, Item.mid).where(
                    Item.mailbox_id == mailbox_id, Item.created_at < before
                )
            )
        }
    ids = plan.item_ids
    for start in range(0, len(ids), batch_size):
        batch = ids[start : start + batch_size]
        mids = [mid_of[i] for i in batch]
        with session_scope(factory) as session:
            # Re-checking mailbox + cut-off makes a stray id harmless.
            live = list(
                session.scalars(
                    select(Item.id).where(
                        Item.id.in_(batch), Item.mailbox_id == mailbox_id, Item.created_at < before
                    )
                )
            )
            if not live:
                continue
            for model in (ItemProperty, Recipient, Attachment):
                session.execute(delete(model).where(model.item_id.in_(live)))
            session.execute(delete(Item).where(Item.id.in_(live)))
            session.execute(
                delete(ItemTombstone).where(
                    ItemTombstone.mailbox_id == mailbox_id, ItemTombstone.mid.in_(mids)
                )
            )
            if device_ids:
                session.execute(
                    delete(SyncClientAdd).where(
                        SyncClientAdd.device_id.in_(device_ids), SyncClientAdd.server_mid.in_(mids)
                    )
                )
            result.removed_items += len(live)
        say(f"  removed {result.removed_items}/{len(ids)} items")

    with session_scope(factory) as session:
        for folder_id in plan.folder_ids:
            folder = session.get(Folder, folder_id)
            if folder is None or folder.mailbox_id != mailbox_id or folder.special_role is not None:
                continue
            # Re-check at delete time: something new may have arrived since the plan.
            if session.scalar(
                select(func.count()).select_from(Item).where(Item.folder_id == folder.id)
            ):
                continue
            if session.scalar(
                select(func.count())
                .select_from(Folder)
                .where(Folder.mailbox_id == mailbox_id, Folder.parent_fid == folder.fid)
            ):
                continue
            fid = folder.fid
            session.execute(delete(FolderPermission).where(FolderPermission.folder_id == folder.id))
            session.execute(
                delete(ItemTombstone).where(
                    ItemTombstone.mailbox_id == mailbox_id, ItemTombstone.folder_fid == fid
                )
            )
            if device_ids:
                session.execute(
                    delete(SyncState).where(
                        SyncState.device_id.in_(device_ids), SyncState.collection_key == str(fid)
                    )
                )
                session.execute(
                    delete(SyncClientAdd).where(
                        SyncClientAdd.device_id.in_(device_ids),
                        SyncClientAdd.collection_key == str(fid),
                    )
                )
            session.delete(folder)
            session.flush()
            result.removed_folders += 1
        say(f"  removed {result.removed_folders} folder(s)")

    with session_scope(factory) as session:
        res = session.execute(
            delete(OutboundMessage).where(
                OutboundMessage.mailbox_id == mailbox_id,
                OutboundMessage.state.in_(_STALE_STATES),
                OutboundMessage.created_at < before,
            )
        )
        result.removed_outbound = getattr(res, "rowcount", 0) or 0
        if result.removed_items or result.removed_folders:
            mailbox = session.get(Mailbox, mailbox_id)
            assert mailbox is not None
            result.old_epoch, result.new_epoch = roll_sync_epoch(session, mailbox)
    return result
