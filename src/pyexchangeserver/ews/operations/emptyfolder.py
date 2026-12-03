"""EmptyFolder ([MS-OXWSFOLD] §3.1.4.5) — bulk-remove a folder's contents.

Removes every normal item of each requested folder (FAI items are invisible,
as everywhere else): HardDelete and SoftDelete delete the rows with per-item
tombstones — the store keeps no dumpster, so the recoverable-items distinction
collapses, mirroring DeleteItem — while MoveToDeletedItems files
them into Deleted Items instead (items already in Deleted Items are removed for good). With
DeleteSubFolders="true" the folder's subfolder subtrees go too (via
delete_folder: hierarchy tombstones plus the item cascade) -- unless a distinguished folder
(Inbox, Calendar, ...) is anywhere in them: Exchange faults such a call with
ErrorDeleteDistinguishedFolder, and so do we, whole, before a single item is removed (an earlier
build emptied what it could and silently kept the distinguished folders -- the audit
holds that an EmptyFolder is never a way to half-destroy a mailbox). Batch semantics
apply: one ``m:EmptyFolderResponseMessage`` per requested folder, so an
unresolvable reference in a batch fails alone (ErrorFolderNotFound) while the
rest succeed.
"""

from __future__ import annotations

from ... import itemactions
from ..access import Right
from ..folders import folder_for_reference
from ..idcodes import folder_reference_error
from ..soap import operation_response, response_message
from .base import EwsContext, operation, requested_folder_elements

#: DisposalType ([MS-OXWSFOLD] §3.1.4.5) — the DeleteType attribute's domain.
_DELETE_TYPES = frozenset({"HardDelete", "SoftDelete", "MoveToDeletedItems"})


@operation("EmptyFolder")
def handle_empty_folder(ctx: EwsContext) -> str:
    delete_type = ctx.request.get("DeleteType", "")
    if delete_type not in _DELETE_TYPES:
        message = response_message("EmptyFolder", "Error", "ErrorInvalidArgument")
        return operation_response("EmptyFolder", [message])
    delete_subfolders = ctx.request.get("DeleteSubFolders", "") in ("true", "1")

    messages: list[str] = []
    for element in requested_folder_elements(ctx.request):
        # Emptying a folder is a WRITE on it: a `<t:Mailbox>`-targeted folder of ANOTHER mailbox is
        # authorized against its ACL (or is not found); it is never the caller's own folder.
        folder = folder_for_reference(
            ctx.session, ctx.mailbox, element, access=ctx.access, right=Right.WRITE
        )
        if folder is None:
            messages.append(
                response_message("EmptyFolder", "Error", folder_reference_error(element))
            )
            continue
        # Soft deletes land in the Deleted Items of the mailbox the folder belongs to. With
        # DeleteSubFolders a distinguished folder anywhere below refuses the call whole, before
        # anything is removed.
        outcome = itemactions.empty_folder(
            ctx.session,
            folder,
            disposal="move" if delete_type == "MoveToDeletedItems" else "hard",
            subfolders=delete_subfolders,
            below="refuse",
            by_id=False,
        )
        if outcome.refused:
            messages.append(
                response_message("EmptyFolder", "Error", "ErrorDeleteDistinguishedFolder")
            )
            continue
        messages.append(response_message("EmptyFolder", "Success", "NoError"))
    return operation_response("EmptyFolder", messages)
