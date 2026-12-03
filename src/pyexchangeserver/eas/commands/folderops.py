"""FolderCreate/FolderDelete/FolderUpdate ([MS-ASCMD] 2.2.2.2/2.2.2.3/2.2.2.5).

Thin command handlers over the store's folder mutations. Each success mints the
next hierarchy SyncKey with the same codec FolderSync uses, so a subsequent
FolderSync against an older key reports the change as Add/Update/Delete. On
failure the response carries a Status element only — the SyncKey MUST NOT be
returned ([MS-ASCMD] 2.2.3.166.2).

The key covers only what THIS client has seen. If another client changed the hierarchy since
the key the phone presented (a folder the Mac made or renamed), the new key keeps the phone's
own watermark, so the next FolderSync delivers that change (and echoes the phone's own, which is
harmless) instead of skipping it forever.
"""

from __future__ import annotations

from sqlalchemy.orm import Session

from ... import folderactions
from ...store import (
    Folder,
    Mailbox,
    child_folder_named,
    create_folder,
    current_watermark,
    delete_folder,
    move_folder,
    sync_hierarchy,
    update_folder,
)
from ..dataclasses.datatypes import parse_int
from ..synckey import encode_sync_key, is_priming, parse_sync_key
from ..wbxml import Element
from .base import (
    EasContext,
    advance_sync_state,
    command,
    find_sync_state,
    folder_by_fid,
    get_sync_state,
    mailbox_for,
    root_fid,
)
from .foldersync import HIERARCHY_KEY, RECIPIENT_INFO_CACHE_ID, RECIPIENT_INFO_CACHE_TYPE

FOLDER_NS = "FolderHierarchy"

#: FolderCreate Type -> MAPI container class for user-created folders
#: ([MS-ASCMD] 2.2.3.186.2). Type 1 is the generic user-created folder (kept as a mail-class
#: folder, which is how FolderSync reports a user folder with no better class). Any other Type is
#: a default/system folder the client may not create (Status 10), except the recipient
#: information cache (Status 3, [MS-ASCMD] 2.2.3.162.2).
_FOLDER_CLASS_BY_CREATE_TYPE: dict[int, str] = {
    1: "IPF.Note",
    12: "IPF.Note",
    13: "IPF.Appointment",
    14: "IPF.Contact",
    15: "IPF.Task",
    16: "IPF.Journal",
    17: "IPF.StickyNote",
}
# The recipient information cache exists only as the virtual FolderSync entry
# (see foldersync.py); a client addressing its well-known ServerId must get the
# dedicated Status 3, not a generic not-found ([MS-ASCMD] 2.2.2.3/2.2.2.5).


def _status_only(command_tag: str, status: str) -> Element:
    response = Element(FOLDER_NS, command_tag)
    response.add(Element(FOLDER_NS, "Status", text=status))
    return response


def _sync_key_status(ctx: EasContext, mailbox: Mailbox) -> str | None:
    """Validate the request SyncKey; an error Status value, or None if valid.

    Absent element -> 10 (semantic error); present but empty, malformed,
    epoch-mismatched, or the priming key (folder operations require an
    established hierarchy sync) -> 9 ([MS-ASCMD] 2.2.3.166.2). A well-formed,
    current-epoch key naming a (device, "hierarchy") pair with no recorded
    SyncState draws the same 9: it cannot be one this server minted for THIS
    device (re-provisioning after a removed partnership swaps device.id and
    orphans the old row — see ``find_sync_state``), so it is rejected exactly
    like a malformed key rather than accepted on faith.
    """
    key_el = ctx.request.find("SyncKey") if ctx.request is not None else None
    if key_el is None:
        return "10"
    presented = key_el.text or ""
    if is_priming(presented) or parse_sync_key(presented, mailbox.sync_epoch) is None:
        return "9"
    if find_sync_state(ctx.session, ctx.device, HIERARCHY_KEY) is None:
        return "9"
    return None


def _resolve_folder(session: Session, mailbox: Mailbox, server_id: str | None) -> Folder | None:
    """Resolve a wire ServerId/ParentId to a folder; "0" means the IPM root."""
    if server_id == "0":
        return folder_by_fid(session, mailbox, root_fid(session, mailbox))
    fid = parse_int(server_id)  # non-numeric -> None -> not-found Status, never a 500
    return folder_by_fid(session, mailbox, fid) if fid is not None else None


def _presented_watermark(ctx: EasContext, mailbox: Mailbox) -> int:
    """The change-number watermark inside the (already validated) request SyncKey: what the
    phone has seen of the hierarchy."""
    key_el = ctx.request.find("SyncKey") if ctx.request is not None else None
    parsed = parse_sync_key(key_el.text or "", mailbox.sync_epoch) if key_el is not None else None
    assert parsed is not None  # _sync_key_status accepted the key
    return parsed.watermark


def _unseen_hierarchy_changes(ctx: EasContext, mailbox: Mailbox) -> int | None:
    """The phone's watermark if other clients changed the hierarchy past it, else ``None``.

    Read BEFORE the mutation (afterwards the phone's own change would count). The scope is
    FolderSync's own -- the IPM subtree, no search root -- so only changes it could deliver
    count.
    """
    watermark = _presented_watermark(ctx, mailbox)
    pending = sync_hierarchy(
        ctx.session,
        mailbox.id,
        watermark,
        include_search_root=False,
        scope_fid=root_fid(ctx.session, mailbox),
    )
    return watermark if pending.folder_changes else None


def _mint_sync_key(ctx: EasContext, mailbox: Mailbox, unseen_from: int | None) -> str:
    """Mint and record the next hierarchy SyncKey (FolderSync's codec and state).

    Runs after the mutation inside the request's serialized transaction, so the
    mailbox's highest change number is the one this operation just stamped. That is the new
    key's watermark -- unless other clients' changes were still unseen (``unseen_from`` is the
    watermark the phone presented): then the key stays at it, and the next FolderSync delivers
    them.
    """
    watermark = (
        unseen_from if unseen_from is not None else current_watermark(ctx.session, mailbox.id)
    )
    new_key = encode_sync_key(mailbox.sync_epoch, watermark)
    state = get_sync_state(ctx.session, ctx.device, HIERARCHY_KEY)
    advance_sync_state(state, new_key, watermark)
    return new_key


@command("FolderCreate")
def handle_folder_create(ctx: EasContext) -> Element:
    mailbox = mailbox_for(ctx.session, ctx.user)
    error = _sync_key_status(ctx, mailbox)
    if error is not None:
        return _status_only("FolderCreate", error)
    assert ctx.request is not None  # _sync_key_status would have returned 10

    name_el = ctx.request.find("DisplayName")
    display_name = name_el.text if name_el is not None else None
    type_el = ctx.request.find("Type")
    parent_el = ctx.request.find("ParentId")
    if not display_name or type_el is None or parent_el is None:
        return _status_only("FolderCreate", "10")

    folder_type = parse_int(type_el.text)
    if folder_type == RECIPIENT_INFO_CACHE_TYPE:
        # A recipient information cache cannot be created ([MS-ASCMD] 2.2.2.2).
        return _status_only("FolderCreate", "3")
    folder_class = (
        _FOLDER_CLASS_BY_CREATE_TYPE.get(folder_type) if folder_type is not None else None
    )
    if folder_class is None:
        # Not a user-created folder Type (e.g. a default folder such as the
        # Inbox) -> Status 10 ([MS-ASCMD] 2.2.3.162.2).
        return _status_only("FolderCreate", "10")

    if parent_el.text == RECIPIENT_INFO_CACHE_ID:
        # A subfolder of the recipient information cache cannot be created.
        return _status_only("FolderCreate", "3")
    parent = _resolve_folder(ctx.session, mailbox, parent_el.text)
    if parent is None:
        return _status_only("FolderCreate", "5")
    # Exchange compares sibling names ignoring case, as EWS does (store.child_folder_named).
    if child_folder_named(ctx.session, mailbox.id, parent.fid, display_name) is not None:
        return _status_only("FolderCreate", "2")
    unseen_from = _unseen_hierarchy_changes(ctx, mailbox)

    try:
        folder = create_folder(
            ctx.session,
            mailbox_id=mailbox.id,
            parent_fid=parent.fid,
            display_name=display_name,
            folder_class=folder_class,
        )
    except Exception:
        ctx.session.rollback()
        return _status_only("FolderCreate", "6")

    response = Element(FOLDER_NS, "FolderCreate")
    response.add(Element(FOLDER_NS, "Status", text="1"))
    response.add(Element(FOLDER_NS, "SyncKey", text=_mint_sync_key(ctx, mailbox, unseen_from)))
    response.add(Element(FOLDER_NS, "ServerId", text=str(folder.fid)))
    return response


@command("FolderDelete")
def handle_folder_delete(ctx: EasContext) -> Element:
    mailbox = mailbox_for(ctx.session, ctx.user)
    error = _sync_key_status(ctx, mailbox)
    if error is not None:
        return _status_only("FolderDelete", error)
    assert ctx.request is not None

    id_el = ctx.request.find("ServerId")
    if id_el is None or not id_el.text:
        return _status_only("FolderDelete", "10")
    if id_el.text == RECIPIENT_INFO_CACHE_ID:
        # The recipient information cache cannot be deleted.
        return _status_only("FolderDelete", "3")
    folder = _resolve_folder(ctx.session, mailbox, id_el.text)
    if folder is None:
        return _status_only("FolderDelete", "4")
    if folderactions.deletion_refusal(ctx.session, folder) is not None:
        # Special system folders cannot be deleted ([MS-ASCMD] 2.2.3.162.3); nor can one holding
        # a built-in folder (left there by an earlier build), which would be destroyed too.
        return _status_only("FolderDelete", "3")
    unseen_from = _unseen_hierarchy_changes(ctx, mailbox)

    try:
        delete_folder(ctx.session, folder)
    except Exception:
        ctx.session.rollback()
        return _status_only("FolderDelete", "6")

    response = Element(FOLDER_NS, "FolderDelete")
    response.add(Element(FOLDER_NS, "Status", text="1"))
    response.add(Element(FOLDER_NS, "SyncKey", text=_mint_sync_key(ctx, mailbox, unseen_from)))
    return response


@command("FolderUpdate")
def handle_folder_update(ctx: EasContext) -> Element:
    mailbox = mailbox_for(ctx.session, ctx.user)
    if ctx.request is not None and ctx.request.find("Status") is not None:
        # A Status element in the request is a semantic error ([MS-ASCMD] 2.2.2.5).
        return _status_only("FolderUpdate", "10")
    error = _sync_key_status(ctx, mailbox)
    if error is not None:
        return _status_only("FolderUpdate", error)
    assert ctx.request is not None

    id_el = ctx.request.find("ServerId")
    if id_el is None or not id_el.text:
        return _status_only("FolderUpdate", "10")
    if id_el.text == RECIPIENT_INFO_CACHE_ID:
        # The recipient information cache cannot be updated. Checked before the
        # remaining required elements: a client addressing "RI" may omit
        # ParentId, and the outcome is Status 3 regardless.
        return _status_only("FolderUpdate", "3")
    name_el = ctx.request.find("DisplayName")
    parent_el = ctx.request.find("ParentId")
    display_name = name_el.text if name_el is not None else None
    if not display_name or parent_el is None:
        return _status_only("FolderUpdate", "10")

    target = _resolve_folder(ctx.session, mailbox, id_el.text)
    if target is None:
        return _status_only("FolderUpdate", "4")
    if target.special_role is not None:
        # Special folders cannot be renamed or moved ([MS-ASCMD] 2.2.3.162.5,
        # Status 2 — Status 3 is reserved for the recipient information cache).
        return _status_only("FolderUpdate", "2")
    parent = _resolve_folder(ctx.session, mailbox, parent_el.text)
    if parent is None:
        return _status_only("FolderUpdate", "5")
    sibling = child_folder_named(
        ctx.session, mailbox.id, parent.fid, display_name, exclude_fid=target.fid
    )
    if sibling is not None:
        return _status_only("FolderUpdate", "2")
    unseen_from = _unseen_hierarchy_changes(ctx, mailbox)

    try:
        if target.parent_fid != parent.fid:
            move_folder(ctx.session, target, parent.fid)
        if target.display_name != display_name:
            update_folder(ctx.session, target, display_name=display_name)
    except ValueError:
        # move_folder rejects a destination inside the moved subtree.
        ctx.session.rollback()
        return _status_only("FolderUpdate", "10")
    except Exception:
        ctx.session.rollback()
        return _status_only("FolderUpdate", "6")

    response = Element(FOLDER_NS, "FolderUpdate")
    response.add(Element(FOLDER_NS, "Status", text="1"))
    response.add(Element(FOLDER_NS, "SyncKey", text=_mint_sync_key(ctx, mailbox, unseen_from)))
    return response
