"""CopyFolder ([MS-OXWSFOLD] §3.1.4.1) — same-mailbox deep subtree copy.

The destination is one m:ToFolderId shared by the whole batch; batch semantics
still apply per folder, so an unresolvable destination fails each requested id
with ErrorMoveCopyFailed rather than faulting the request, as does a copy that
would land a folder under itself or one of its own descendants, or that would
cross mailboxes (the store's guards — see :func:`pyexchangeserver.store.copy_folder`).
A successful copy creates a brand-new subtree under the destination — fresh
FolderIds and fresh ItemIds throughout — and returns the new top folder's
IdOnly shape; the source subtree is left completely untouched.
"""

from __future__ import annotations

from ...store import Folder, child_folder_named, copy_folder
from ..access import Right
from ..folders import folder_for_reference
from ..idcodes import folder_reference_error
from ..serializers import serialize_folder
from ..soap import first_child, operation_response, response_message
from .base import EwsContext, operation, requested_folder_elements


def _destination(ctx: EwsContext) -> Folder | None:
    """Resolve m:ToFolderId's DistinguishedFolderId/FolderId child, or None."""
    node = first_child(ctx.request, "ToFolderId")
    if node is None:
        return None
    target = next(iter(node), None)
    if target is None:
        return None
    # Copying a folder in is a WRITE on the destination (see MoveFolder).
    return folder_for_reference(
        ctx.session, ctx.mailbox, target, access=ctx.access, right=Right.WRITE
    )


@operation("CopyFolder")
def handle_copy_folder(ctx: EwsContext) -> str:
    destination = _destination(ctx)
    messages: list[str] = []
    for element in requested_folder_elements(ctx.request):
        if destination is None:
            messages.append(
                response_message("CopyFolder", "Error", "ErrorMoveCopyFailed", "<m:Folders/>")
            )
            continue
        folder = folder_for_reference(ctx.session, ctx.mailbox, element, access=ctx.access)
        if folder is None:
            messages.append(
                response_message(
                    "CopyFolder", "Error", folder_reference_error(element), "<m:Folders/>"
                )
            )
            continue
        if destination.mailbox_id != folder.mailbox_id:
            # Same-mailbox only ([MS-OXWSCDATA] ErrorCrossMailboxMoveCopy). (A folder with no items
            # would otherwise be recreated in the other mailbox -- the item copy is what refused.)
            messages.append(
                response_message("CopyFolder", "Error", "ErrorCrossMailboxMoveCopy", "<m:Folders/>")
            )
            continue
        if (
            child_folder_named(
                ctx.session, destination.mailbox_id, destination.fid, folder.display_name
            )
            is not None
        ):
            # The destination already holds a folder of that name (ErrorFolderExists).
            messages.append(
                response_message("CopyFolder", "Error", "ErrorFolderExists", "<m:Folders/>")
            )
            continue
        try:
            new_folder = copy_folder(ctx.session, folder, destination)
        except ValueError:
            messages.append(
                response_message("CopyFolder", "Error", "ErrorMoveCopyFailed", "<m:Folders/>")
            )
            continue
        folders = f"<m:Folders>{serialize_folder(ctx.session, new_folder, 'IdOnly')}</m:Folders>"
        messages.append(response_message("CopyFolder", "Success", "NoError", folders))
    return operation_response("CopyFolder", messages)
