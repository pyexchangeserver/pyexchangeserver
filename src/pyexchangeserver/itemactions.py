"""What the user does to a stored message, once, for EAS, EWS and the web.

The follow-up flag bag reader and builders, set read, set follow-up flag, mark as junk, and
mark a whole folder read (06), then delete to Deleted Items, move, and empty a folder (07), each
existed as a copy in the EWS operations, the EAS commands and the web Mail app. This module is
the body they share. It imports nothing from
``eas/``, ``ews/`` or ``web/``; a rule that belongs to one front-end (which items an action
targets, whether an unchanged item counts, the wire parsing) stays there and reaches here as a
parameter or as a step around the call.
"""

from __future__ import annotations

import enum
import json
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from sqlalchemy import ColumnElement, func, or_, select
from sqlalchemy.orm import Session

from . import folderactions
from .store import (
    Folder,
    Item,
    SpecialFolder,
    delete_folder,
    delete_item,
    folder_subtree,
    folder_within,
    move_item,
    touch_item,
    update_item,
)
from .store.constants import FLAG_KEY
from .store.properties import apply_property_changes
from .store.service import drop_scheduled_hold, folder_by_role

if TYPE_CHECKING:
    from .rspamd import LearnQueue

#: The message classes an EAS e-mail collection serves ([MS-ASEMAIL] 2.2.2.49 MessageClass): the
#: mail classes of that table and everything below them (the spec: "this protocol supports the
#: following message classes as well as all subclasses of the same namespaces"; case-insensitive)
#: -- IPM.Note (+ .SMIME ...), IPM.InfoPathForm, the meeting messages (IPM.Schedule.Meeting.*,
#: IPM.Notification.Meeting; the whole IPM.Schedule family is meeting traffic, never a calendar
#: item), IPM.Post, the voice classes (IPM.Octel.Voice, IPM.Voicenotes), IPM.Sharing, and the
#: server-generated reports (``REPORT.*``). A calendar item, contact, task, note or contact group
#: is none of these. ``eas.dataclasses.base`` re-exports it (it builds ``MAIL_FENCE`` from it).
MAIL_CLASS_ROOTS: tuple[str, ...] = (
    "IPM.Note",
    "IPM.InfoPathForm",
    "IPM.Schedule",
    "IPM.Notification",
    "IPM.Post",
    "IPM.Octel.Voice",
    "IPM.Voicenotes",
    "IPM.Sharing",
    "REPORT",
)

#: The follow-up display text iOS shows when a flag carries no explicit type; kept from a stored
#: bag across a complete<->flagged toggle when present.
DEFAULT_FLAG_TYPE = "Flag for follow up"


def flag_bag(stored: str | None) -> dict | None:
    """The stored ``FLAG_KEY`` value as a flag bag, or ``None`` when it holds none.

    A value that is empty, is not JSON, or is JSON but not an object (``"[1]"``, ``"1"``,
    ``"null"``) reads as no flag, on every front-end (F5: EWS and EAS used to fail on such a
    value, the web already read it as no flag). No current code writes one; the reader is
    defensive.
    """
    if not stored:
        return None
    try:
        bag = json.loads(stored)
    except ValueError:
        return None
    return bag if isinstance(bag, dict) else None


def kept_flag_type(stored: str | None) -> str:
    """The FlagType to keep across a flag write: the stored bag's (as text), else the default."""
    bag = flag_bag(stored)
    kept = bag.get("FlagType") if bag is not None else None
    return str(kept) if kept else DEFAULT_FLAG_TYPE


def flagged_bag(
    stored: str | None, start: str | None = None, due: str | None = None
) -> dict[str, str]:
    """The stored bag for an active follow-up flag (Status 2), keeping the stored FlagType.

    ``start`` / ``due`` are the EWS-only StartDate/DueDate keys, added when given.
    """
    bag = {"Status": "2", "FlagType": kept_flag_type(stored)}
    if start is not None:
        bag["StartDate"] = start
    if due is not None:
        bag["DueDate"] = due
    return bag


def mail_class_clause() -> ColumnElement[bool]:
    """:data:`MAIL_CLASS_ROOTS` (``eas.dataclasses.base.MAIL_FENCE``) as SQL: a mail class is one
    of the roots or below one (case-insensitive). Plain ``IPM.Note``, nearly every message, is
    tested first and cheaply: the OR stops there, so a big folder does not pay for the other roots
    on every row."""
    lowered = func.lower(Item.message_class)
    return or_(
        Item.message_class == "IPM.Note",
        *(
            or_(lowered == root.lower(), lowered.like(f"{root.lower()}.%"))
            for root in MAIL_CLASS_ROOTS
        ),
    )


def set_follow_up(session: Session, item: Item, flagged: bool) -> bool:
    """Flag (``Status`` 2) or clear the follow-up flag of one message; True when it changed.

    "Set a state" semantics (the web's quick action): an already flagged message keeps its bag
    (and any StartDate/DueDate) and an unflagged one stays as it is, with no change number moved
    for either. A change goes through the bag writer and ``touch_item``. EWS UpdateItem and EAS
    Sync keep their own field paths (the protocols answer a new ChangeKey on every write).
    """
    row = next((p for p in item.properties if p.prop_key == FLAG_KEY), None)
    if flagged:
        bag = flag_bag(row.value_text if row is not None else None)
        if bag is not None and str(bag.get("Status")) == "2":
            return False
        stored = row.value_text if row is not None else None
        apply_property_changes(
            item, {FLAG_KEY: json.dumps({"Status": "2", "FlagType": kept_flag_type(stored)})}
        )
    else:
        if row is None:
            return False
        apply_property_changes(item, {FLAG_KEY: None})
    touch_item(session, item)
    return True


def set_read(session: Session, item: Item, read: bool) -> bool:
    """Mark one message read or unread through ``update_item`` (so phones and Macs sync it).

    True when it changed; an item that already has the state is left alone (no change number).
    No read receipt is ever sent.
    """
    if item.is_read == read:
        return False
    update_item(session, item, is_read=read)
    return True


def mark_junk(
    session: Session,
    item: Item,
    *,
    is_junk: bool,
    destination: Folder | None,
    learn: LearnQueue | None,
) -> bool:
    """EWS MarkAsJunk for one message: the spam filter learns the explicit classification, then
    the message moves to ``destination`` (the Junk folder for junk, else the Inbox) when one is
    given and it is not already there. True when it moved.

    Learning happens whether or not it moves (the classification is the training signal);
    ``learn`` is the request's :class:`~pyexchangeserver.rspamd.LearnQueue` or ``None`` when
    rspamd is not configured. A move mints a new mid, as Exchange does; a message already in its
    destination stays put with its id. A caller that must refuse when the destination folder is
    missing (the web) does so before calling, so it never trains the filter on a refusal.
    """
    if learn is not None:
        learn.marked(item, is_junk=is_junk)
    if destination is None or item.folder_id == destination.id:
        return False
    move_item(session, item, destination, assign_new_mid=True)
    return True


def mark_folder_read(
    session: Session,
    folder: Folder,
    *,
    read: bool = True,
    mail_only: bool,
    by_id: bool,
    limit: int | None = None,
) -> int:
    """Set every message of ``folder`` that is not yet ``read`` to ``read``; how many changed.

    Never touches a hidden (FAI) item. ``mail_only`` restricts it to mail classes
    (:func:`mail_class_clause`, applied in SQL before the LIMIT): the web, which marks mail
    folders' mail; EWS MarkAllItemsAsRead passes ``False`` and marks every item.
    ``limit`` caps one call (the web works a folder in batches, each in its own transaction).
    ``by_id`` adds ``ORDER BY Item.id``: a batched caller needs a stable order to repeat until a
    short batch comes back (the web passes ``True``). EWS passes ``False``: no ORDER BY, so SQLite
    keeps walking ``ix_item_folder_change`` and the items come in the store's change-number order,
    which decides which item gets which change number (that order is kept as it was).
    """
    query = select(Item).where(
        Item.folder_id == folder.id,
        Item.is_associated.is_(False),
        Item.is_read != read,
    )
    if mail_only:
        query = query.where(mail_class_clause())
    if by_id:
        query = query.order_by(Item.id)
    if limit is not None:
        query = query.limit(limit)
    changed = 0
    for item in session.scalars(query).all():
        if set_read(session, item, read):
            changed += 1
    return changed


# --------------------------------------------------------------------------------------------
# Delete, move, empty
# --------------------------------------------------------------------------------------------


class Disposal(enum.Enum):
    """What :func:`soft_delete` did with a message."""

    #: Moved to Deleted Items; the message has a NEW ``mid`` (the old one is tombstoned).
    MOVED = "moved"
    #: Removed for good, with a tombstone: it was already in Deleted Items.
    DELETED = "deleted"


@dataclass(frozen=True, slots=True)
class EmptyOutcome:
    """What :func:`empty_folder` did: ``count`` messages removed or moved by this call; ``more``
    when a batched call stopped at its limit and some remain (call again in a new transaction);
    ``refused`` when the whole call was refused (a built-in folder below, ``below="refuse"``) and
    nothing was touched."""

    count: int = 0
    more: bool = False
    refused: bool = False


def deleted_items_folder(session: Session, mailbox_id: int) -> Folder:
    """The Deleted Items folder of a mailbox; ``LookupError`` if there is none (default folders
    always exist, so that is unreachable: each caller keeps its own policy for it, s02-D9)."""
    folder = folder_by_role(session, mailbox_id, SpecialFolder.DELETED)
    if folder is None:  # pragma: no cover - default folders always exist
        raise LookupError(f"mailbox {mailbox_id} has no deleted-items folder")
    return folder


def in_deleted_items(session: Session, item: Item, deleted_items: Folder) -> bool:
    """Whether the message is in Deleted Items or in a folder below it. The folder is read with
    ``session.get`` (the ``item.folder`` relationship can be stale after a move in the same
    transaction)."""
    folder = session.get(Folder, item.folder_id)
    return folder is not None and folder_within(session, folder, deleted_items)


def soft_delete(
    session: Session,
    item: Item,
    *,
    trash_scope: Literal["subtree", "folder"],
    deleted_items: Folder | None = None,
) -> Disposal:
    """Delete one message the way a user does: into Deleted Items, or for good if it is there.

    A message that is not in Deleted Items moves there with a NEW mid, as Exchange does
    ([MS-OXWSCORE] S01_TC20; the source folder reports a Delete and Deleted Items an Add). One
    that already is in Deleted Items has nowhere further to go and is removed with a tombstone.
    ``trash_scope`` says what "already in Deleted Items" means: ``"subtree"`` (EWS DeleteItem,
    the web: Deleted Items or any folder below it) or ``"folder"`` (EAS Sync Delete: only the
    Deleted Items folder itself, so a message inside a subfolder of it moves to the root again).

    The Deleted Items folder is the message's own mailbox's (``deleted_items`` skips the lookup
    for a caller that has it). A caller whose policy for a missing Deleted Items folder differs
    (EAS: hard delete) checks first; here it is a ``LookupError``. The calendar and task
    branches of a delete (cancellations, one occurrence) stay with their callers.
    """
    trash = (
        deleted_items
        if deleted_items is not None
        else deleted_items_folder(session, item.mailbox_id)
    )
    inside = (
        in_deleted_items(session, item, trash)
        if trash_scope == "subtree"
        else item.folder_id == trash.id
    )
    if inside:
        delete_item(session, item)
        return Disposal.DELETED
    move_item(session, item, trash, assign_new_mid=True)
    return Disposal.MOVED


def user_move(
    session: Session,
    item: Item,
    destination: Folder,
    *,
    learn: LearnQueue | None,
    same_folder: Literal["skip", "remint"],
) -> bool:
    """Move one message the way a user does; True when it moved.

    The spam filter learns first (``learn.moved``: into Junk from elsewhere is spam, out of Junk
    into the Inbox ham), with the SOURCE folder's role read before the move retargets the item;
    then the message moves with a NEW mid (the old id is tombstoned). ``same_folder`` says what
    a move into the folder the message is already in does: ``"skip"`` does nothing at all (no
    learning, no change; the web, MarkAsJunk, EAS after its own Status 4), ``"remint"`` goes
    through anyway, so the old id stops resolving (EWS MoveItem, [MS-OXWSCORE] S06_TC03).
    """
    if same_folder == "skip" and item.folder_id == destination.id:
        return False
    if learn is not None:
        source = session.get(Folder, item.folder_id)
        learn.moved(
            item, source.special_role if source is not None else None, destination.special_role
        )
    move_item(session, item, destination, assign_new_mid=True)
    return True


def purge_items(
    session: Session,
    folders: list[Folder],
    limit: int,
    *,
    subfolder_items: Literal["cascade", "tombstone"],
) -> int:
    """Delete up to ``limit`` messages held by ``folders``, in ``Item.id`` order; how many went.

    Never touches a hidden (FAI) item. ``"tombstone"`` records each as deleted, as
    ``delete_item`` does (the folder stays, so its clients are told); ``"cascade"`` is a plain
    row delete, as the item cascade of ``delete_folder`` does it (the folder goes too, and with it
    what its clients hold). The web's batched empty and folder delete call it (always with
    ``"tombstone"`` since F6; the emptied folder's own messages are always tombstoned).
    """
    if limit <= 0 or not folders:
        return 0
    items = session.scalars(
        select(Item)
        .where(Item.folder_id.in_([f.id for f in folders]), Item.is_associated.is_(False))
        .order_by(Item.id)
        .limit(limit)
    ).all()
    for item in items:
        if subfolder_items == "tombstone":
            delete_item(session, item)
        else:
            drop_scheduled_hold(session, item)
            session.delete(item)
    session.flush()
    return len(items)


def _keeps(session: Session, child: Folder) -> bool:
    """Whether an emptied folder's direct child is a built-in folder or holds one anywhere below
    it (what ``below="skip"`` leaves alone: ``delete_folder`` takes the whole subtree)."""
    return folderactions.deletion_refusal(session, child) is not None


def empty_folder(
    session: Session,
    folder: Folder,
    *,
    disposal: Literal["hard", "move"],
    subfolders: bool,
    below: Literal["refuse", "skip"],
    by_id: bool,
    limit: int | None = None,
    subfolder_items: Literal["cascade", "tombstone"] = "cascade",
) -> EmptyOutcome:
    """Empty a folder of its normal messages (and, with ``subfolders``, of its subfolders).

    Hidden (FAI) items stay. ``disposal="hard"`` removes each message with a tombstone;
    ``"move"`` files it in Deleted Items under a new mid instead (and a subfolder there, renamed
    when its name is taken), except in or below Deleted Items itself, where it is removed for good.
    ``subfolders`` removes each direct subfolder after the messages (``delete_folder``: hierarchy
    tombstones and the item cascade). ``below`` is the rule for a built-in folder in a subtree:
    ``"refuse"`` answers ``refused`` before anything is touched, on every call (EWS, the web);
    ``"skip"`` keeps a direct subfolder that is or holds one, and removes the others (EAS).

    ``limit=None`` is one pass (EWS, EAS). With a ``limit`` (the web, ``hard`` only) at most that
    many messages go per call, in ``Item.id`` order: the folder's own first, then those of the
    subfolders (``subfolder_items`` says whether each is tombstoned), and ``more`` says some
    remain; the call that finds none left removes the subfolders. ``by_id`` orders a one-pass
    call by id (a batched call always is); EWS and EAS pass ``False``: no ORDER BY, the store's
    own order, which decides which message gets which change number (kept as it was).
    """
    batched = limit is not None
    if batched and (disposal != "hard" or not by_id):
        raise ValueError("a batched empty is hard-delete and ordered by id")
    if not batched and subfolder_items != "cascade":
        raise ValueError("subfolder messages are purged one by one only in batches")
    subtree: list[Folder] = []
    if below == "refuse" and subfolders:
        subtree = folder_subtree(session, folder)[1:]
        if any(f.special_role is not None for f in subtree):
            return EmptyOutcome(refused=True)
    trash = deleted_items_folder(session, folder.mailbox_id) if disposal == "move" else None
    # What is already in Deleted Items (emptying it, or a folder beneath it) is removed for good:
    # "move to Deleted Items" has nowhere further to go.
    moving = trash is not None and not folder_within(session, folder, trash)

    def children() -> list[Folder]:
        return list(
            session.scalars(
                select(Folder).where(
                    Folder.mailbox_id == folder.mailbox_id, Folder.parent_fid == folder.fid
                )
            ).all()
        )

    if limit is not None:
        gone = purge_items(session, [folder], limit, subfolder_items="tombstone")
        if subfolders:
            if below == "skip":
                purge_set = [
                    f
                    for child in children()
                    if not _keeps(session, child)
                    for f in folder_subtree(session, child)
                ]
            else:
                purge_set = subtree
            gone += purge_items(session, purge_set, limit - gone, subfolder_items=subfolder_items)
        if gone >= limit:
            return EmptyOutcome(count=gone, more=True)
    else:
        query = select(Item).where(Item.folder_id == folder.id, Item.is_associated.is_(False))
        if by_id:
            query = query.order_by(Item.id)
        gone = 0
        for item in session.scalars(query).all():
            if moving:
                assert trash is not None
                move_item(session, item, trash, assign_new_mid=True)
            else:
                delete_item(session, item)
            gone += 1
    if subfolders:
        for child in children():
            if below == "skip" and _keeps(session, child):
                continue
            if moving:
                assert trash is not None
                # The subfolder goes to Deleted Items with its items, as the items did
                # ([MS-OXWSFOLD] 3.1.4.5 R37802); a name Deleted Items already holds is made
                # unique, never merged into or dropped.
                folderactions.move_folder_to_deleted_items(session, child, deleted_items=trash)
            else:
                delete_folder(session, child)
    return EmptyOutcome(count=gone)
