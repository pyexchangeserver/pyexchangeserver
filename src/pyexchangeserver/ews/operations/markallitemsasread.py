"""MarkAllItemsAsRead ([MS-OXWSCORE] §3.1.4.5) — bulk-set a folder's read flags.

Sets ``is_read`` on every normal item of each requested folder (FAI items are
invisible, as everywhere else) through :func:`~pyexchangeserver.store.update_item`,
so each flipped item gets its own change number and later SyncFolderItems
deltas report it as a Change. Items already carrying the requested flag are
skipped — no change number moves for a no-op. m:SuppressReadReceipts is
accepted but meaningless here: the server never sends read receipts. Batch
semantics apply per folder in m:FolderIds (an unresolvable reference fails
alone with ErrorFolderNotFound).
"""

from __future__ import annotations

from ... import itemactions
from ..access import Right
from ..folders import folder_for_reference
from ..idcodes import folder_reference_error
from ..soap import first_child, operation_response, response_message
from .base import EwsContext, operation, requested_folder_elements


@operation("MarkAllItemsAsRead")
def handle_mark_all_items_as_read(ctx: EwsContext) -> str:
    flag = first_child(ctx.request, "ReadFlag")
    read = (flag.text or "").strip() == "true" if flag is not None else True
    messages: list[str] = []
    for reference in requested_folder_elements(ctx.request):
        folder = folder_for_reference(
            ctx.session, ctx.mailbox, reference, access=ctx.access, right=Right.WRITE
        )
        if folder is None:
            messages.append(
                response_message("MarkAllItemsAsRead", "Error", folder_reference_error(reference))
            )
            continue
        itemactions.mark_folder_read(ctx.session, folder, read=read, mail_only=False, by_id=False)
        messages.append(response_message("MarkAllItemsAsRead", "Success", "NoError"))
    return operation_response("MarkAllItemsAsRead", messages)
