"""FolderSync ([MS-ASCMD] 2.2.1.5) — synchronize the folder hierarchy."""

from __future__ import annotations

from sqlalchemy.orm import Session

from ...store import ChangeKind, Mailbox, SyncResult, sync_hierarchy
from ...store.special_folders import eas_folder_type
from ..synckey import encode_sync_key, is_priming, parse_sync_key
from ..wbxml import Element
from .base import (
    EasContext,
    advance_sync_state,
    command,
    find_sync_state,
    get_sync_state,
    mailbox_for,
    root_fid,
)

FOLDER_NS = "FolderHierarchy"

#: SyncState collection key for the device's folder-hierarchy sync. Ping's
#: Status-7 check reads the same state to decide whether a FolderSync is due.
HIERARCHY_KEY = "hierarchy"

#: Exchange's well-known ServerId / FolderSync Type for the recipient
#: information cache (Exchange 2013+ surfaces one in every hierarchy).
RECIPIENT_INFO_CACHE_ID = "RI"
RECIPIENT_INFO_CACHE_TYPE = 19


def hierarchy_delta(session: Session, mailbox: Mailbox, watermark: int) -> SyncResult:
    """The folder changes a FolderSync presenting a key at ``watermark`` is told: the ONE answer
    to "does this device's folder list need syncing?".

    ActiveSync lists the IPM subtree: the folders below the IPM root. The mailbox root, the
    Finder and anything else outside that subtree is non-IPM, which Exchange hides from
    ActiveSync, so the advertised hierarchy stays exactly the EAS-visible set. FolderSync sends
    these changes and Ping answers Status 7 ("folder hierarchy sync required", [MS-ASCMD]
    2.2.1.13) when there are any -- the same call for both, so a Ping can never ask for a
    FolderSync that has nothing to deliver, and an item changing (which never touches a folder
    row) can never ask for one at all.
    """
    return sync_hierarchy(
        session,
        mailbox.id,
        watermark,
        include_search_root=False,
        scope_fid=root_fid(session, mailbox),
    )


@command("FolderSync")
def handle_folder_sync(ctx: EasContext) -> Element:
    response = Element(FOLDER_NS, "FolderSync")
    # A SyncKey-0 FolderSync asks to start the hierarchy over, and its answer says so on the wire
    # ([MS-ASHTTP] 3.2.5.1): the X-MS-RP headers. A delta FolderSync does not; the Status 9
    # refusals below turn it on again, because then the server does require a restart.
    opening = ctx.request.find("SyncKey") if ctx.request is not None else None
    ctx.reinitialize = opening is not None and is_priming(opening.text or "")
    if ctx.request is not None and any(c.tag != "SyncKey" for c in ctx.request.children):
        # The request schema allows exactly one child (folderhierarchy:SyncKey);
        # anything else is out-of-schema and draws common Status 102
        # ([MS-ASCMD] 2.2.4 / R4815 — S21_TC07 sends an airsyncbase:FileReference).
        response.add(Element(FOLDER_NS, "Status", text="102"))
        return response
    key_el = ctx.request.find("SyncKey") if ctx.request is not None else None
    if key_el is None:
        # SyncKey element absent -> Status 10: semantic/syntactic error
        # ([MS-ASCMD] 2.2.3.162.4). Error responses carry Status only.
        response.add(Element(FOLDER_NS, "Status", text="10"))
        return response
    presented = key_el.text or ""

    mailbox = mailbox_for(ctx.session, ctx.user)
    epoch = mailbox.sync_epoch
    parsed = parse_sync_key(presented, epoch)
    if parsed is None:
        # Malformed/mismatched SyncKey (including present-but-empty) -> Status 9:
        # client re-primes from 0 ([MS-ASCMD] 2.2.3.166.4).
        ctx.reinitialize = True
        response.add(Element(FOLDER_NS, "Status", text="9"))
        return response
    priming = is_priming(presented)
    if not priming and find_sync_state(ctx.session, ctx.device, HIERARCHY_KEY) is None:
        # A well-formed, current-epoch key with no recorded hierarchy
        # SyncState cannot be one this server minted for THIS device —
        # re-provisioning after a removed partnership swaps device.id and
        # orphans the old row (see find_sync_state). Same Status 9 an
        # unparseable key already draws: the client re-primes from 0.
        ctx.reinitialize = True
        response.add(Element(FOLDER_NS, "Status", text="9"))
        return response

    parent_root = root_fid(ctx.session, mailbox)
    result = hierarchy_delta(ctx.session, mailbox, parsed.watermark)
    changes = result.folder_changes
    if priming:
        # Priming baseline: the client has nothing yet; stream only Adds/Updates.
        changes = [c for c in changes if c.kind is not ChangeKind.DELETE]

    new_key = encode_sync_key(epoch, result.new_watermark)
    state = get_sync_state(ctx.session, ctx.device, HIERARCHY_KEY)
    advance_sync_state(state, new_key, result.new_watermark)

    response.add(Element(FOLDER_NS, "Status", text="1"))
    response.add(Element(FOLDER_NS, "SyncKey", text=new_key))
    changes_el = response.add(Element(FOLDER_NS, "Changes"))
    count = len(changes) + (1 if priming else 0)  # + the virtual RI-cache Add
    changes_el.add(Element(FOLDER_NS, "Count", text=str(count)))
    for change in changes:
        if change.kind is ChangeKind.DELETE:
            delete_el = changes_el.add(Element(FOLDER_NS, "Delete"))
            delete_el.add(Element(FOLDER_NS, "ServerId", text=str(change.fid)))
            continue
        folder = change.folder
        assert folder is not None
        tag = "Add" if change.kind is ChangeKind.ADD else "Update"
        entry = changes_el.add(Element(FOLDER_NS, tag))
        entry.add(Element(FOLDER_NS, "ServerId", text=str(folder.fid)))
        parent = "0" if folder.parent_fid in (None, parent_root) else str(folder.parent_fid)
        entry.add(Element(FOLDER_NS, "ParentId", text=parent))
        entry.add(Element(FOLDER_NS, "DisplayName", text=folder.display_name))
        entry.add(
            Element(
                FOLDER_NS,
                "Type",
                text=str(eas_folder_type(folder.special_role, folder.folder_class)),
            )
        )
    if priming:
        # Virtual recipient-information-cache entry, matching Exchange 2013+
        # (MS-ASCMD S02_TC07 resolves its ParentId from this Add). It has no
        # store row and never changes, so it is announced only on a full
        # (SyncKey 0) baseline and can never appear in a delta as
        # Add/Update/Delete. Item Sync against "RI" finds no collection, and
        # FolderCreate/Delete/Update addressing it hit the well-known-id
        # guards in folderops.py. Real clients that do not sync Type-19
        # folders (e.g. iOS) simply ignore the entry.
        entry = changes_el.add(Element(FOLDER_NS, "Add"))
        entry.add(Element(FOLDER_NS, "ServerId", text=RECIPIENT_INFO_CACHE_ID))
        entry.add(Element(FOLDER_NS, "ParentId", text="0"))
        entry.add(Element(FOLDER_NS, "DisplayName", text="RecipientInfo"))
        entry.add(Element(FOLDER_NS, "Type", text=str(RECIPIENT_INFO_CACHE_TYPE)))
    return response
