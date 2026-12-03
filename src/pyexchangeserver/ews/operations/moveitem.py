"""MoveItem ([MS-OXWSCORE] §3.1.4.7) — move items to another folder.

The destination is one m:ToFolderId shared by the whole batch; batch semantics
still apply per item, so an unresolvable destination fails each requested id
with ErrorFolderNotFound (ErrorInvalidIdMalformed for a destination id that is garbage) rather
than faulting the request. A successful move
mints a *new* mid for the destination row and returns it in an IdOnly item, so
the returned ItemId differs from the source's and a GetItem on the old id
returns ErrorItemNotFound (the [MS-OXWSCORE] MoveItem cases assert exactly this
source-id invalidation — S0x_TC03). CopyItem (a fresh copy, source retained) is
its sibling in :mod:`.copyitem`.

A move into the Junk folder (from any other) or out of it into the Inbox is also what a content
spam filter learns from: with rspamd configured, the item's stored MIME is taught to it as spam
or ham after the request commits (``EwsContext.learn``).

An occurrence of a recurring appointment is not an item of its own: an ``OccurrenceItemId`` (or an
occurrence's ItemId) is ErrorCalendarCannotMoveOrCopyOccurrence, while a ``RecurringMasterItemId``
names the series through one of its occurrences and moves it (:mod:`..occurrences`).
"""

from __future__ import annotations

from ... import itemactions
from ...store import Folder
from ..access import Right
from ..folders import folder_for_reference
from ..idcodes import folder_reference_error
from ..occurrences import CANNOT_MOVE_OR_COPY, references, resolve
from ..serializers import serialize_item
from ..soap import first_child, operation_response, response_message
from .base import EwsContext, operation


def _destination_error(ctx: EwsContext) -> str:
    """The response code for a ToFolderId that names no folder (what Exchange answers is
    ErrorFolderNotFound, or ErrorInvalidIdMalformed for an id that is garbage)."""
    node = first_child(ctx.request, "ToFolderId")
    return folder_reference_error(next(iter(node), None) if node is not None else None)


def _destination(ctx: EwsContext) -> Folder | None:
    """Resolve m:ToFolderId's DistinguishedFolderId/FolderId child, or None."""
    node = first_child(ctx.request, "ToFolderId")
    if node is None:
        return None
    target = next(iter(node), None)
    if target is None:
        return None
    return folder_for_reference(ctx.session, ctx.mailbox, target)


@operation("MoveItem")
def handle_move_item(ctx: EwsContext) -> str:
    destination = _destination(ctx)
    messages: list[str] = []
    for node in references(first_child(ctx.request, "ItemIds")):
        if destination is None:
            messages.append(
                response_message("MoveItem", "Error", _destination_error(ctx), "<m:Items/>")
            )
            continue
        ref = resolve(ctx.session, ctx.mailbox, None, node, Right.READ)
        if ref.item is None or ref.occurrence is not None:
            code = ref.error if ref.item is None else CANNOT_MOVE_OR_COPY
            messages.append(response_message("MoveItem", "Error", code, "<m:Items/>"))
            continue
        item = ref.item
        # The user's own move into / out of Junk is rspamd's training signal (see
        # LearnQueue.moved); a move into the item's own folder goes through too, so the old id
        # stops resolving (S06_TC03).
        itemactions.user_move(ctx.session, item, destination, learn=ctx.learn, same_folder="remint")
        items = f"<m:Items>{serialize_item(item, 'IdOnly')}</m:Items>"
        messages.append(response_message("MoveItem", "Success", "NoError", items))
    return operation_response("MoveItem", messages)
