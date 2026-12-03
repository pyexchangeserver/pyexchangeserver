"""MarkAsJunk ([MS-OXWSCORE] §3.1.4.6) — flag items as junk and optionally move.

The store keeps no per-item junk flag and no per-sender block list, so the
whole operation is the MoveItem="true" side effect: IsJunk="true" moves each
item to the Junk Email role folder, IsJunk="false" back to the Inbox, via
:func:`~pyexchangeserver.itemactions.mark_junk` (which moves with a new mid, as
Exchange does, so the ItemId changes across the move; an item already in its
destination stays put; the returned m:MovedItemId carries the current id and
the bumped ChangeKey). With MoveItem="false" the operation is a per-item Success no-op.
If the role folder is missing (default folders make this unreachable in
practice), the item is returned unmoved with NoError and its current id as
MovedItemId — a store-provisioning gap should not surface as a client error.
Batch semantics apply per id (unknown ids fail alone with ErrorItemNotFound).

The classification is also what a content spam filter learns from: with rspamd configured,
IsJunk="true" teaches it each item's stored MIME as spam and IsJunk="false" as ham, after the
request commits (``EwsContext.learn``), regardless of MoveItem.
"""

from __future__ import annotations

from ... import itemactions
from ...store import SpecialFolder
from ...store.service import folder_by_role
from ..folders import encode_change_key
from ..items import encode_item_id, item_for_item_id
from ..soap import operation_response, response_message
from .base import EwsContext, operation, requested_item_ids


@operation("MarkAsJunk")
def handle_mark_as_junk(ctx: EwsContext) -> str:
    is_junk = ctx.request.get("IsJunk", "true") == "true"
    move = ctx.request.get("MoveItem", "false") == "true"
    destination = None
    if move:
        role = SpecialFolder.JUNK if is_junk else SpecialFolder.INBOX
        destination = folder_by_role(ctx.session, ctx.mailbox.id, role)

    messages: list[str] = []
    for value in requested_item_ids(ctx.request):
        item = item_for_item_id(ctx.session, ctx.mailbox, value)
        if item is None:
            messages.append(response_message("MarkAsJunk", "Error", "ErrorItemNotFound"))
            continue
        inner = ""
        # The user's explicit classification is rspamd's training signal whether or not the item
        # is also moved (MoveItem="false" is a plain "this is / is not junk"); an item already in
        # its destination stays put.
        itemactions.mark_junk(
            ctx.session, item, is_junk=is_junk, destination=destination, learn=ctx.learn
        )
        if move:
            inner = (
                f'<m:MovedItemId Id="{encode_item_id(ctx.mailbox.id, item.mid)}" '
                f'ChangeKey="{encode_change_key(item.change_number)}"/>'
            )
        messages.append(response_message("MarkAsJunk", "Success", "NoError", inner))
    return operation_response("MarkAsJunk", messages)
