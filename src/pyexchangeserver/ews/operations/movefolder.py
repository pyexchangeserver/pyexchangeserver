"""MoveFolder ([MS-OXWSFOLD] §3.1.4.7) — move folders under another parent.

The destination is one m:ToFolderId shared by the whole batch; batch semantics
still apply per folder, so an unresolvable destination fails each requested id
with ErrorMoveCopyFailed rather than faulting the request, as does a move that
would put a folder under itself or one of its descendants (the store's cycle
guard). A successful move keeps the folder's FolderId (the fid is stable
across moves) and returns the bumped ChangeKey in an IdOnly folder. A distinguished folder
(Inbox, Calendar, ...) is never moved: ErrorMoveDistinguishedFolder.
"""

from __future__ import annotations

from ...store import Folder, child_folder_named, move_folder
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
    # Moving a folder in is a WRITE on the destination (a `<t:Mailbox>`-targeted destination of
    # another mailbox is authorized against its ACL, or not found -- never the caller's own).
    return folder_for_reference(
        ctx.session, ctx.mailbox, target, access=ctx.access, right=Right.WRITE
    )


@operation("MoveFolder")
def handle_move_folder(ctx: EwsContext) -> str:
    destination = _destination(ctx)
    messages: list[str] = []
    for element in requested_folder_elements(ctx.request):
        if destination is None:
            messages.append(
                response_message("MoveFolder", "Error", "ErrorMoveCopyFailed", "<m:Folders/>")
            )
            continue
        folder = folder_for_reference(
            ctx.session, ctx.mailbox, element, access=ctx.access, right=Right.WRITE
        )
        if folder is None:
            messages.append(
                response_message(
                    "MoveFolder", "Error", folder_reference_error(element), "<m:Folders/>"
                )
            )
            continue
        if folder.special_role is not None:
            # Inbox, Calendar, ... are fixed: moved under another folder they would be lost to the
            # client that addresses them by role, and deleted with it ([MS-OXWSCDATA]).
            messages.append(
                response_message(
                    "MoveFolder", "Error", "ErrorMoveDistinguishedFolder", "<m:Folders/>"
                )
            )
            continue
        if destination.mailbox_id != folder.mailbox_id:
            # A folder cannot move between mailboxes ([MS-OXWSCDATA] ErrorCrossMailboxMoveCopy);
            # without this the destination's fid would be read in the SOURCE's mailbox.
            messages.append(
                response_message("MoveFolder", "Error", "ErrorCrossMailboxMoveCopy", "<m:Folders/>")
            )
            continue
        if (
            destination.fid != folder.parent_fid
            and child_folder_named(
                ctx.session,
                destination.mailbox_id,
                destination.fid,
                folder.display_name,
                exclude_fid=folder.fid,
            )
            is not None
        ):
            # The destination already holds a folder of that name (ErrorFolderExists).
            messages.append(
                response_message("MoveFolder", "Error", "ErrorFolderExists", "<m:Folders/>")
            )
            continue
        try:
            move_folder(ctx.session, folder, destination.fid)
        except ValueError:
            messages.append(
                response_message("MoveFolder", "Error", "ErrorMoveCopyFailed", "<m:Folders/>")
            )
            continue
        folders = f"<m:Folders>{serialize_folder(ctx.session, folder, 'IdOnly')}</m:Folders>"
        messages.append(response_message("MoveFolder", "Success", "NoError", folders))
    return operation_response("MoveFolder", messages)
