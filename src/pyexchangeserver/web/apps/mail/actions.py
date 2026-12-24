"""Mail: what the user does to messages and folders.

The web's OWN versions of the EWS operations the Mail UI needs: nothing here is
imported from ``ews``; every write goes through ``store.service``. Each function is held to its EWS
precedent by ``tests/web/mail/test_actions.py``.

WRITE TABLE (what each action stores, and the EWS call that stores the same):

=========================  ========================================  ============================
Action                     Stored as                                 Same as
=========================  ========================================  ============================
flag / unflag              ``FLAG_KEY`` bag ``{"Status": "2",        EWS UpdateItem ``item:Flag``
                           "FlagType": "Flag for follow up"}``;      (``itemactions.flagged_bag``);
                           removed to unflag; ``update_item``        EAS Sync Change ``email:Flag``
                           bumps the change number
read / unread              ``Item.is_read`` through ``update_item``  EWS UpdateItem ``IsRead``
move (and Archive)         ``move_item(assign_new_mid=True)``: the   EWS MoveItem
                           old mid is tombstoned, a new one returns
delete                     soft: move to Deleted Items (new mid);    EWS DeleteItem
                           an item already in Deleted Items (or      ``MoveToDeletedItems``
                           below it) is removed for good
Junk / Not junk            move to the Junk folder / the Inbox (new  EWS MarkAsJunk ``MoveItem``
                           mid) and one rspamd learning event        (``LearnQueue.marked``)
move into / out of Junk    a plain move, plus ``LearnQueue.moved``   EWS MoveItem
empty Trash / Junk         ``delete_item`` for every item, the       EWS EmptyFolder ``HardDelete``
                           folders beneath with their contents       with ``DeleteSubFolders``
                           (``delete_folder``); in batches
folder create              ``create_folder`` under the IPM root or   EWS CreateFolder (a sibling of
                           a user folder, ``IPF.Note``; a taken      that name: ErrorFolderExists)
                           name is refused
folder rename              ``update_folder(display_name=...)``       EWS UpdateFolder
folder move                ``move_folder``                           EWS MoveFolder
folder delete              ``delete_folder`` (subtree and messages;  EWS DeleteFolder ``HardDelete``
                           the messages first, in batches)
=========================  ========================================  ============================

Choices (the spec is silent): the Mail UI handles mail items only, so EWS DeleteItem's meeting
cancellation and task-occurrence branches (calendar and task items belong to other apps) are not
here. Quick actions (flag, read, move, delete) carry no ``change_number``: they set a state or move
a message and never overwrite content, so a stale page cannot lose an edit by taking one (spec
§2.6 rule 5 applies to the compose draft, ``drafts.py``). A message that no longer exists is simply
not acted on; when none of the requested messages exists the caller answers 404.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.orm import Session

from .... import folderactions, itemactions
from ....rspamd import LearnQueue
from ....store import (
    DistinguishedFolderError,
    Folder,
    Item,
    SpecialFolder,
    child_folder_named,
    create_folder,
    delete_folder,
    folder_subtree,
    move_folder,
    update_folder,
)
from ....store.service import folder_by_role
from ...core.textinput import strip_xml_illegal
from .model import ARCHIVE_NAME

#: The most messages one action touches (a multi-select, a conversation, "select all").
MAX_TARGETS = 500
#: The most messages one transaction of a bulk action ("mark all as read", "empty", deleting a
#: folder) touches. SQLite has ONE writer: while a transaction runs, inbound mail, the phone's sync
#: and the Mac wait on it and fail with "database is locked" after five seconds, so a folder is
#: worked through in transactions of this size with the writer lock free in between (the handler
#: pauses :data:`BATCH_PAUSE`).
BATCH_SIZE = 100
#: The pause between two batches, in seconds: longer than the longest sleep (100 ms) of SQLite's
#: busy handler, so every writer that is waiting polls the lock at least once in the gap.
BATCH_PAUSE = 0.12
#: A folder name's longest length, and the characters it may not hold.
MAX_FOLDER_NAME = 255
_FLAG_TYPE = "Flag for follow up"
_FORBIDDEN_NAME_CHARS = frozenset("\\/\x00")

#: The names the Archive folder goes by: "Archive", or "Archive (2)" when another kind of folder
#: already has that name.
_ARCHIVE_NAME = re.compile(rf"{ARCHIVE_NAME}(?: \(\d+\))?")

#: Roles a message may be moved INTO from the web (Drafts, Sent and Outbox are where mail is made,
#: not filed).
_MOVE_TARGET_ROLES = frozenset(
    {SpecialFolder.INBOX.value, SpecialFolder.JUNK.value, SpecialFolder.DELETED.value}
)
#: The folders "empty" works on: Trash and Junk.
EMPTYABLE_ROLES = frozenset({SpecialFolder.DELETED.value, SpecialFolder.JUNK.value})


@dataclass(frozen=True, slots=True)
class Moved:
    """A message that now has a new ``mid`` (the old one is gone) and where it came from."""

    mid: int
    from_fid: int


@dataclass(frozen=True, slots=True)
class ActionResult:
    #: Messages acted on.
    count: int = 0
    #: Messages that moved (for Undo): their new ``mid`` and the folder they left.
    moved: tuple[Moved, ...] = ()
    #: Messages removed for good.
    deleted: int = 0
    #: The Junk / Not-Junk events this action made, for ``RspamdClient.dispatch`` after the commit.
    learn: LearnQueue | None = field(default=None, compare=False)
    #: A refusal the user can read ("" when the action was done).
    error: str = ""
    #: A bulk action (empty) did one batch and more messages remain: call it again.
    more: bool = False


def new_learn_queue(enabled: bool) -> LearnQueue | None:
    """A queue only when rspamd is configured: an unconfigured server never reads a body."""
    return LearnQueue() if enabled else None


# --------------------------------------------------------------------------------------------
# Finding the messages an action is about
# --------------------------------------------------------------------------------------------


def target_items(
    session: Session, mailbox_id: int, mids: Sequence[int], *, conversation: bool = False
) -> list[Item]:
    """The messages of this mailbox among ``mids`` (a foreign or deleted one is left out), in the
    order asked. With ``conversation`` each is followed by its conversation-mates IN ITS OWN FOLDER
    (the rule for an action on a threaded row). Capped at :data:`MAX_TARGETS`: the first
    conversation that does not fit, and those after it, are left whole, so that no row stays behind
    without its newest messages (one that is longer than that by itself is cut)."""
    wanted = list(dict.fromkeys(mids))[:MAX_TARGETS]
    if not wanted:
        return []
    found = {
        item.mid: item
        for item in session.scalars(
            select(Item).where(
                Item.mailbox_id == mailbox_id,
                Item.mid.in_(wanted),
                Item.is_associated.is_(False),
                itemactions.mail_class_clause(),
            )
        )
    }
    items = [found[mid] for mid in wanted if mid in found]
    if not conversation:
        return items
    taken: dict[int, Item] = {}
    for item in items:
        if item.id in taken:
            continue  # it came along with an earlier one
        row = {item.id: item}
        if item.conversation_id is not None:
            mates = select(Item).where(
                Item.mailbox_id == mailbox_id,
                Item.folder_id == item.folder_id,
                Item.conversation_id == item.conversation_id,
                Item.is_associated.is_(False),
                itemactions.mail_class_clause(),
            )
            for mate in session.scalars(mates):
                row.setdefault(mate.id, mate)
        if taken and len(taken) + len(row) > MAX_TARGETS:
            break
        taken |= row
    return list(taken.values())[:MAX_TARGETS]


def _folder_fid(session: Session, item: Item) -> int:
    folder = session.get(Folder, item.folder_id)
    assert folder is not None
    return folder.fid


# --------------------------------------------------------------------------------------------
# Flag and read state
# --------------------------------------------------------------------------------------------


def set_flag(session: Session, items: Sequence[Item], flagged: bool) -> int:
    """Flag (``Status`` 2) or clear the follow-up flag. Returns how many messages changed."""
    changed = 0
    for item in items:
        if itemactions.set_follow_up(session, item, flagged):
            changed += 1
    return changed


def set_read_state(session: Session, items: Sequence[Item], read: bool) -> int:
    changed = 0
    for item in items:
        if itemactions.set_read(session, item, read):
            changed += 1
    return changed


def mark_folder_read(
    session: Session, mailbox_id: int, folder_fid: int, *, limit: int = BATCH_SIZE
) -> int | None:
    """Up to ``limit`` unread messages of a folder are read now; how many were. A caller that
    wants the whole folder calls again, each time in its own transaction (:data:`BATCH_SIZE`),
    until fewer than ``limit`` come back. ``None``: no such mail folder."""
    folder = _mail_folder(session, mailbox_id, folder_fid)
    if folder is None:
        return None
    return itemactions.mark_folder_read(session, folder, mail_only=True, by_id=True, limit=limit)


def _mail_folder(session: Session, mailbox_id: int, fid: int) -> Folder | None:
    return session.scalar(
        select(Folder).where(
            Folder.mailbox_id == mailbox_id,
            Folder.fid == fid,
            Folder.folder_class.like("IPF.Note%"),
        )
    )


# --------------------------------------------------------------------------------------------
# Moving, deleting, Junk
# --------------------------------------------------------------------------------------------


def move_destination(session: Session, mailbox_id: int, fid: int) -> Folder | None:
    """The folder a message may be moved into, or ``None``: a user folder, the Inbox, Junk or
    Trash (not Drafts, Sent or Outbox, and not a calendar or contacts folder)."""
    folder = _mail_folder(session, mailbox_id, fid)
    if folder is None:
        return None
    if folder.special_role is not None and folder.special_role not in _MOVE_TARGET_ROLES:
        return None
    return folder


def _move_all(
    session: Session,
    items: Sequence[Item],
    destination: Folder,
    learn: LearnQueue | None,
) -> list[Moved]:
    moved: list[Moved] = []
    for item in items:
        source_fid = _folder_fid(session, item)
        if itemactions.user_move(
            session,
            item,
            destination,
            learn=learn,
            same_folder="skip",
        ):
            moved.append(Moved(item.mid, source_fid))
    return moved


def move_messages(
    session: Session,
    mailbox_id: int,
    items: Sequence[Item],
    destination_fid: int,
    *,
    learn: LearnQueue | None = None,
    restoring: bool = False,
) -> ActionResult:
    """Move messages to a folder (Move..., drag and drop, Undo). Into Junk from elsewhere teaches
    the spam filter spam, out of Junk into the Inbox ham (``LearnQueue.moved``, as EWS MoveItem).
    ``restoring`` (Undo) may put a message back into any mail folder it came from."""
    destination = (
        _mail_folder(session, mailbox_id, destination_fid)
        if restoring
        else move_destination(session, mailbox_id, destination_fid)
    )
    if destination is None:
        return ActionResult(error="That folder cannot hold messages.")
    moved = _move_all(session, items, destination, learn)
    return ActionResult(count=len(moved), moved=tuple(moved), learn=learn)


def in_trash(session: Session, mailbox_id: int, items: Sequence[Item]) -> bool:
    """Whether any of the messages is in Deleted Items (or a folder below it)."""
    trash = itemactions.deleted_items_folder(session, mailbox_id)
    return any(itemactions.in_deleted_items(session, item, trash) for item in items)


def delete_messages(
    session: Session, mailbox_id: int, items: Sequence[Item], *, confirmed: bool = False
) -> ActionResult:
    """EWS DeleteItem ``MoveToDeletedItems``: to Trash with a new mid; a message already in Trash
    is removed for good, which needs ``confirmed`` (nothing is touched without it)."""
    trash = itemactions.deleted_items_folder(session, mailbox_id)
    in_bin = [item for item in items if itemactions.in_deleted_items(session, item, trash)]
    if in_bin and not confirmed:
        return ActionResult(error="Deleting from Trash cannot be undone.")
    moved: list[Moved] = []
    deleted = 0
    for item in items:
        source_fid = _folder_fid(session, item)
        disposal = itemactions.soft_delete(
            session, item, trash_scope="subtree", deleted_items=trash
        )
        if disposal is itemactions.Disposal.DELETED:  # nowhere further to move it to
            deleted += 1
        else:
            moved.append(Moved(item.mid, source_fid))
    return ActionResult(count=len(moved) + deleted, moved=tuple(moved), deleted=deleted)


def mark_junk(
    session: Session,
    mailbox_id: int,
    items: Sequence[Item],
    *,
    is_junk: bool,
    learn: LearnQueue | None = None,
) -> ActionResult:
    """EWS MarkAsJunk with ``MoveItem``: Junk moves to the Junk folder, Not junk to the Inbox; the
    spam filter learns the explicit classification once per message (``LearnQueue.marked``)."""
    destination = folder_by_role(
        session, mailbox_id, SpecialFolder.JUNK if is_junk else SpecialFolder.INBOX
    )
    if destination is None:  # pragma: no cover - default folders always exist
        return ActionResult(error="There is no such folder.")
    moved: list[Moved] = []
    for item in items:
        source_fid = _folder_fid(session, item)
        if itemactions.mark_junk(
            session, item, is_junk=is_junk, destination=destination, learn=learn
        ):
            moved.append(Moved(item.mid, source_fid))
    return ActionResult(count=len(items), moved=tuple(moved), learn=learn)


def archive_folder(session: Session, mailbox_id: int) -> Folder:
    """The mail folder named Archive under the IPM root, created now when there is none.

    A sibling of that name that is not a mail folder (the Notes app's, say) does not count and is
    not made a second "Archive" next to (two folders of one name under one parent are
    refused everywhere else, and every Archive after the first would have made yet another). The
    new folder is then "Archive (2)", "Archive (3)" ..., found again by that name next time."""
    root = folder_by_role(session, mailbox_id, SpecialFolder.ROOT)
    assert root is not None
    siblings = session.scalars(
        select(Folder)
        .where(Folder.mailbox_id == mailbox_id, Folder.parent_fid == root.fid)
        .order_by(Folder.fid)
    ).all()
    for sibling in siblings:
        if _ARCHIVE_NAME.fullmatch(sibling.display_name.strip().casefold()) and (
            sibling.folder_class.startswith("IPF.Note")
        ):
            return sibling
    name, number = "Archive", 1
    while child_folder_named(session, mailbox_id, root.fid, name) is not None:
        number += 1
        name = f"Archive ({number})"
    return create_folder(
        session,
        mailbox_id=mailbox_id,
        parent_fid=root.fid,
        display_name=name,
        folder_class="IPF.Note",
    )


def archive_messages(session: Session, mailbox_id: int, items: Sequence[Item]) -> ActionResult:
    """Move messages to the Archive folder, created on first use."""
    destination = archive_folder(session, mailbox_id)
    moved = _move_all(session, items, destination, None)
    return ActionResult(count=len(moved), moved=tuple(moved))


def _subtree_folders(session: Session, root: Folder) -> list[Folder]:
    """The folder and every folder beneath it, the folder first."""
    return folder_subtree(session, root)


def empty_folder(
    session: Session, mailbox_id: int, folder_fid: int, *, limit: int = BATCH_SIZE
) -> ActionResult:
    """EWS EmptyFolder ``HardDelete`` with ``DeleteSubFolders`` of Trash or Junk: every message
    goes for good, the folders beneath go with their contents.

    At most ``limit`` messages per call (:data:`BATCH_SIZE`); ``more`` says that
    some remain, and the caller calls again in a new transaction. The subfolders are removed by
    the call that finds nothing left to delete (their messages went first, each recorded as
    deleted, so that removal is small)."""
    folder = _mail_folder(session, mailbox_id, folder_fid)
    if folder is None or folder.special_role not in EMPTYABLE_ROLES:
        return ActionResult(error="Only Trash and Junk can be emptied.")
    outcome = itemactions.empty_folder(
        session,
        folder,
        disposal="hard",
        subfolders=True,
        below="refuse",
        by_id=True,
        limit=limit,
        # the subfolders' messages are recorded as deleted too, while their folders still exist:
        # a device or the Mac that holds them is told at once, even if the empty stops (F6)
        subfolder_items="tombstone",
    )
    if outcome.refused:
        return ActionResult(error="That folder holds a protected folder.")  # EWS: refused whole
    return ActionResult(count=outcome.count, deleted=outcome.count, more=outcome.more)


# --------------------------------------------------------------------------------------------
# Folders
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class FolderResult:
    fid: int | None = None
    error: str = ""
    #: A folder delete did one batch and messages remain: call it again.
    more: bool = False


def _clean_name(raw: str) -> str:
    """A folder name on one line without the characters XML cannot hold (``strip_xml_illegal``: they
    would make the Mac's folder answers malformed); "" for one with a slash, backslash or NUL."""
    if any(c in _FORBIDDEN_NAME_CHARS for c in raw):
        return ""
    return " ".join(strip_xml_illegal(raw).split())


def _name_problem(name: str) -> str:
    if not name:
        return "Give the folder a name (it cannot hold / or \\)."
    if len(name) > MAX_FOLDER_NAME:
        return f"The name can have at most {MAX_FOLDER_NAME} characters."
    return ""


def user_folder(session: Session, mailbox_id: int, fid: int) -> Folder | None:
    """A folder the user made: a mail folder with no special role."""
    folder = _mail_folder(session, mailbox_id, fid)
    return folder if folder is not None and folder.special_role is None else None


def _parent_fid(session: Session, mailbox_id: int, parent_fid: int | None) -> int | None:
    """The parent a folder may go under: the IPM root (``parent_fid`` ``None``) or a user folder
    (a mail folder with no special role). Deleted Items and Junk themselves are built-in, so they
    are never a parent; a user folder inside either is (this makes no check of its own for that)."""
    root = folder_by_role(session, mailbox_id, SpecialFolder.ROOT)
    assert root is not None
    if parent_fid is None or parent_fid == root.fid:
        return root.fid
    parent = user_folder(session, mailbox_id, parent_fid)
    return parent.fid if parent is not None else None


def create_mail_folder(
    session: Session, mailbox_id: int, name: str, parent_fid: int | None = None
) -> FolderResult:
    clean = _clean_name(name)
    problem = _name_problem(clean)
    if problem:
        return FolderResult(error=problem)
    parent = _parent_fid(session, mailbox_id, parent_fid)
    if parent is None:
        return FolderResult(error="That parent folder does not exist.")
    if child_folder_named(session, mailbox_id, parent, clean) is not None:
        return FolderResult(error="A folder with that name already exists there.")
    folder = create_folder(
        session,
        mailbox_id=mailbox_id,
        parent_fid=parent,
        display_name=clean,
        folder_class="IPF.Note",
    )
    return FolderResult(fid=folder.fid)


def rename_mail_folder(session: Session, mailbox_id: int, fid: int, name: str) -> FolderResult:
    folder = user_folder(session, mailbox_id, fid)
    if folder is None:
        return FolderResult(error="That folder cannot be renamed.")
    clean = _clean_name(name)
    problem = _name_problem(clean)
    if problem:
        return FolderResult(error=problem)
    if folder.parent_fid is not None and (
        child_folder_named(session, mailbox_id, folder.parent_fid, clean, exclude_fid=folder.fid)
        is not None
    ):
        return FolderResult(error="A folder with that name already exists there.")
    update_folder(session, folder, display_name=clean)
    return FolderResult(fid=folder.fid)


def move_mail_folder(
    session: Session, mailbox_id: int, fid: int, new_parent_fid: int | None
) -> FolderResult:
    folder = user_folder(session, mailbox_id, fid)
    if folder is None:
        return FolderResult(error="That folder cannot be moved.")
    parent = _parent_fid(session, mailbox_id, new_parent_fid)
    if parent is None:
        return FolderResult(error="That parent folder does not exist.")
    if (
        child_folder_named(session, mailbox_id, parent, folder.display_name, exclude_fid=folder.fid)
        is not None
    ):
        return FolderResult(error="A folder with that name already exists there.")
    try:
        move_folder(session, folder, parent)
    except DistinguishedFolderError:
        return FolderResult(error="That folder cannot be moved.")
    except ValueError:
        return FolderResult(error="A folder cannot go inside itself.")
    return FolderResult(fid=folder.fid)


def delete_mail_folder(
    session: Session, mailbox_id: int, fid: int, *, limit: int = BATCH_SIZE
) -> FolderResult:
    """Delete a user folder with everything in it (EWS DeleteFolder ``HardDelete``); a protected
    folder, or one whose subtree holds a protected folder, is refused.

    A big folder goes in batches like :func:`empty_folder`: each call removes up to ``limit``
    messages of the subtree and says ``more`` while some remain; the call that finds none left
    deletes the folders (hierarchy tombstones, as ``delete_folder`` writes them). The messages go
    with a tombstone each (F6), not by the folder's cascade, so the batches before the last tell
    the devices what is gone."""
    folder = user_folder(session, mailbox_id, fid)
    if folder is None or folderactions.deletion_refusal(session, folder) is not None:
        return FolderResult(error="That folder cannot be deleted.")
    # each message is recorded as deleted while its folder exists (F6), so a delete that stops
    # after a batch has told every device about the messages already gone
    if (
        itemactions.purge_items(
            session, _subtree_folders(session, folder), limit, subfolder_items="tombstone"
        )
        >= limit
    ):
        return FolderResult(fid=fid, more=True)
    delete_folder(session, folder)
    return FolderResult(fid=fid)


def list_mids(
    session: Session,
    mailbox_id: int,
    scope,  # noqa: ANN001
    search,  # noqa: ANN001
    *,
    grouped: bool = False,
) -> list[int]:
    """The ids of the rows the list shows for ``scope`` (and ``search``), newest first, at most
    :data:`MAX_TARGETS`: what "select all" ticks without the page having loaded them. The row of a
    ``grouped`` list is a conversation and has the id of its newest message (``list_messages``). Its
    older messages are not listed: in the selection they would stay when the user takes the tick
    off the row, and go with the rest."""
    from .model import _RECEIVED, _ranked, _scope_clauses, is_grouped  # noqa: PLC0415

    clauses = _scope_clauses(
        mailbox_id, scope, search if search is not None and search.valid else None
    )
    if is_grouped(scope, search, grouped):
        ranked = _ranked(clauses)
        rows = select(ranked.c.mid).where(ranked.c.rn == 1)
        rows = rows.order_by(ranked.c.received.desc(), ranked.c.mid.desc())
    else:
        rows = select(Item.mid).join(Folder, Folder.id == Item.folder_id).where(*clauses)
        rows = rows.order_by(_RECEIVED.desc(), Item.mid.desc())
    return list(session.scalars(rows.limit(MAX_TARGETS)))


def folder_message_count(session: Session, mailbox_id: int, fid: int) -> int:
    """How many messages a folder and its subfolders hold (for the delete confirmation)."""
    from sqlalchemy import func  # noqa: PLC0415

    folder = _mail_folder(session, mailbox_id, fid)
    if folder is None:
        return 0
    ids = [f.fid for f in _subtree_folders(session, folder)]
    return int(
        session.scalar(
            select(func.count())
            .select_from(Item)
            .join(Folder, Folder.id == Item.folder_id)
            .where(
                Folder.mailbox_id == mailbox_id,
                Folder.fid.in_(ids),
                Item.is_associated.is_(False),
            )
        )
        or 0
    )
