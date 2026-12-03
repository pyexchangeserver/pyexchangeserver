"""DeleteFolder ([MS-OXWSFOLD] §3.1.4.4) — delete folders by id.

HardDelete and SoftDelete both remove the subtree and leave hierarchy
tombstones — the store keeps no dumpster, so the recoverable-items distinction
collapses, mirroring DeleteItem. MoveToDeletedItems reparents the
folder under Deleted Items instead (renamed "name (2)", ... when Deleted Items already holds one
of that name, as EmptyFolder does) -- unless it is already in Deleted Items (or beneath it,
where a plain reparent would only hoist it), in which case deleting it again removes it for good.
A distinguished folder (special_role set) -- or a folder whose subtree contains one -- is refused
with ErrorDeleteDistinguishedFolder: a client losing its Inbox or Calendar breaks the account
beyond repair. Batch semantics apply: one ``m:DeleteFolderResponseMessage`` per requested id, so a
bad id in a batch fails alone while the rest succeed.
"""

from __future__ import annotations

from ... import folderactions
from ...store import (
    SpecialFolder,
    delete_folder,
    folder_within,
)
from ...store.service import folder_by_role
from ..access import Right
from ..folders import folder_for_reference
from ..idcodes import folder_reference_error
from ..soap import operation_response, response_message
from .base import EwsContext, operation, requested_folder_elements

#: DisposalType ([MS-OXWSFOLD] §3.1.4.4) — the DeleteType attribute's domain.
_DELETE_TYPES = frozenset({"HardDelete", "SoftDelete", "MoveToDeletedItems"})


@operation("DeleteFolder")
def handle_delete_folder(ctx: EwsContext) -> str:
    delete_type = ctx.request.get("DeleteType", "")
    if delete_type not in _DELETE_TYPES:
        message = response_message("DeleteFolder", "Error", "ErrorInvalidArgument")
        return operation_response("DeleteFolder", [message])

    messages: list[str] = []
    for element in requested_folder_elements(ctx.request):
        folder = folder_for_reference(
            ctx.session, ctx.mailbox, element, access=ctx.access, right=Right.WRITE
        )
        if folder is None:
            messages.append(
                response_message("DeleteFolder", "Error", folder_reference_error(element))
            )
            continue
        if folderactions.deletion_refusal(ctx.session, folder) is not None:
            # The folder is distinguished, or its subtree holds a distinguished folder (an Inbox
            # moved under it by an earlier build): deleting -- or moving to Deleted Items --
            # would destroy or relocate it.
            messages.append(
                response_message("DeleteFolder", "Error", "ErrorDeleteDistinguishedFolder")
            )
            continue
        # Soft deletes land in the Deleted Items of the mailbox the folder belongs to.
        deleted_items = folder_by_role(ctx.session, folder.mailbox_id, SpecialFolder.DELETED)
        if deleted_items is None:  # pragma: no cover - default folders always exist
            raise LookupError(f"mailbox {folder.mailbox_id} has no deleted-items folder")
        if delete_type == "MoveToDeletedItems" and not folder_within(
            ctx.session, folder, deleted_items
        ):
            try:
                folderactions.move_folder_to_deleted_items(
                    ctx.session, folder, deleted_items=deleted_items
                )
            except ValueError:
                # Deleted Items sits inside the target subtree (a prior move
                # put it there) — reparenting would orphan the subtree.
                messages.append(response_message("DeleteFolder", "Error", "ErrorMoveCopyFailed"))
                continue
        else:
            delete_folder(ctx.session, folder)
        messages.append(response_message("DeleteFolder", "Success", "NoError"))
    return operation_response("DeleteFolder", messages)
