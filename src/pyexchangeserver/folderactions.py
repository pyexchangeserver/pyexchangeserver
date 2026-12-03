"""What may be done to a whole folder, once, for EAS, EWS and the web.

"May this folder be deleted" and "move a folder into Deleted Items" each existed as a copy in the
EWS DeleteFolder / EmptyFolder operations, the EAS FolderDelete command and the web Mail,
Calendar, Notes and Reminders apps. This module is the body they share. It imports only the
store; a rule that belongs to one front-end (how a missing folder is reported, the wording of a
refusal, the status code it maps to) stays there and reads the answer of :func:`deletion_refusal`.

Folder create, rename and move are not here on purpose: EAS FolderUpdate and EWS UpdateFolder each
keep their own sequence of checks and writes.
"""

from __future__ import annotations

import enum

from sqlalchemy.orm import Session

from .store import (
    Folder,
    SpecialFolder,
    child_folder_named,
    distinguished_folder_below,
    move_folder,
)
from .store.service import folder_by_role


class Refusal(enum.Enum):
    """Why a folder may not be deleted."""

    #: The folder is itself a built-in folder (Inbox, Calendar, ...).
    DISTINGUISHED = "distinguished"
    #: A built-in folder sits anywhere below it (an earlier build could leave one there); deleting
    #: or moving the subtree would destroy or relocate it.
    DISTINGUISHED_BELOW = "distinguished-below"


def deletion_refusal(session: Session, folder: Folder) -> Refusal | None:
    """Why ``folder`` may not be deleted (or soft-deleted), or ``None`` if it may.

    The folder's own role is judged first, then its subtree. Each front-end maps the answer to its
    own outcome (EWS ``ErrorDeleteDistinguishedFolder``, EAS ``Status`` 3, the web's messages).
    """
    if folder.special_role is not None:
        return Refusal.DISTINGUISHED
    if distinguished_folder_below(session, folder) is not None:
        return Refusal.DISTINGUISHED_BELOW
    return None


def move_folder_to_deleted_items(
    session: Session, folder: Folder, *, deleted_items: Folder | None = None
) -> None:
    """Reparent ``folder`` under Deleted Items, renaming it "name (n)" if the name is taken.

    ``deleted_items`` is the Deleted Items folder of the folder's own mailbox; a caller that has it
    already passes it, otherwise it is looked up (``LookupError`` if there is none: default folders
    always exist, so that is unreachable). The unique name is worked out first and assigned only
    once the move has happened (so a move that raises ``ValueError``, Deleted Items inside the
    subtree, leaves the folder's name alone); the move and the rename share one change number.
    """
    if deleted_items is None:
        deleted_items = folder_by_role(session, folder.mailbox_id, SpecialFolder.DELETED)
        if deleted_items is None:  # pragma: no cover - default folders always exist
            raise LookupError(f"mailbox {folder.mailbox_id} has no deleted-items folder")
    base = folder.display_name
    name, number = base, 1
    while (
        child_folder_named(
            session, deleted_items.mailbox_id, deleted_items.fid, name, exclude_fid=folder.fid
        )
        is not None
    ):
        number += 1
        name = f"{base} ({number})"
    move_folder(session, folder, deleted_items.fid)
    folder.display_name = name
