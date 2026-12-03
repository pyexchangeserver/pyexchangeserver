"""CopyItem ([MS-OXWSCORE] §3.1.4.1) — copy items to another folder.

Like MoveItem, the destination is one m:ToFolderId shared by the whole batch
and batch semantics apply per item (an unresolvable destination fails each id
with ErrorFolderNotFound, or ErrorInvalidIdMalformed for a garbage destination id).
Unlike MoveItem, a copy is a brand-new item: the
returned IdOnly item carries a *fresh* ItemId (distinct from the source), the
source is left in place, and the content (subject, body, per-class properties,
recipients, attachments) is duplicated into the destination via the store's
:func:`~pyexchangeserver.store.copy_item`.

An occurrence of a recurring appointment is not an item of its own: an ``OccurrenceItemId`` (or an
occurrence's ItemId) is ErrorCalendarCannotMoveOrCopyOccurrence, while a ``RecurringMasterItemId``
names the series through one of its occurrences and copies it (:mod:`..occurrences`).
"""

from __future__ import annotations

from ...store import Folder, copy_item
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


@operation("CopyItem")
def handle_copy_item(ctx: EwsContext) -> str:
    destination = _destination(ctx)
    messages: list[str] = []
    for node in references(first_child(ctx.request, "ItemIds")):
        if destination is None:
            messages.append(
                response_message("CopyItem", "Error", _destination_error(ctx), "<m:Items/>")
            )
            continue
        ref = resolve(ctx.session, ctx.mailbox, None, node, Right.READ)
        if ref.item is None or ref.occurrence is not None:
            code = ref.error if ref.item is None else CANNOT_MOVE_OR_COPY
            messages.append(response_message("CopyItem", "Error", code, "<m:Items/>"))
            continue
        item = ref.item
        copy = copy_item(ctx.session, item, destination)
        items = f"<m:Items>{serialize_item(copy, 'IdOnly')}</m:Items>"
        messages.append(response_message("CopyItem", "Success", "NoError", items))
    return operation_response("CopyItem", messages)
