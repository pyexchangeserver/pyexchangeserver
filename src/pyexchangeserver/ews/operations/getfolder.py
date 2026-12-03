"""GetFolder ([MS-OXWSFOLD] §3.1.4.6) — fetch folders by id or well-known name.

macOS clients open an account by resolving distinguished folders (inbox,
calendar, contacts, ...) to concrete FolderIds, then address everything else by
those ids. Batch semantics apply: one ``m:GetFolderResponseMessage`` per
requested id, so a bad id in a batch fails alone (ErrorFolderNotFound) while
the rest succeed. A request is answered for at most ``MAX_REQUESTED_IDS`` ids and
``MAX_ANSWER_BYTES`` of answer; each id past either gets ErrorBatchProcessingStopped
(:func:`.base.answer_ids`).
"""

from __future__ import annotations

from xml.etree.ElementTree import Element

from ..folders import folder_for_reference
from ..idcodes import FOLDER_NOT_FOUND, ITEM_NOT_FOUND, folder_reference_error
from ..serializers import serialize_folder
from ..soap import first_child, local_name, operation_response, response_message
from .base import (
    EwsContext,
    answer_ids,
    base_shape,
    operation,
    requested_folder_extended_field_uris,
    requested_folder_fields,
)


def _requested_folder_elements(request: Element) -> list[Element]:
    """The FolderIds children (DistinguishedFolderId/FolderId elements) in order —
    kept as elements so a DistinguishedFolderId's ``<t:Mailbox>`` cross-mailbox
    target reaches :func:`folder_for_reference`."""
    folder_ids = first_child(request, "FolderIds")
    if folder_ids is None:
        return []
    return [c for c in folder_ids if local_name(c.tag) in ("DistinguishedFolderId", "FolderId")]


@operation("GetFolder")
def handle_get_folder(ctx: EwsContext) -> str:
    shape = base_shape(ctx.request)
    extra = requested_folder_fields(ctx.request)
    extended = requested_folder_extended_field_uris(ctx.request)
    # A Default/AllProperties GetFolder carries EffectiveRights (Exchange emits it
    # in both non-IdOnly shapes); FOLD S07_TC03 reads it back without naming the
    # FieldURI. SyncFolderHierarchy does not add it, so its shape is unchanged.
    if shape != "IdOnly":
        extra = extra | {"EffectiveRights"}

    def answer(element: Element) -> str:
        folder = folder_for_reference(ctx.session, ctx.mailbox, element, access=ctx.access)
        if folder is None:
            code = folder_reference_error(element)
            if code == FOLDER_NOT_FOUND and local_name(element.tag) == "FolderId":
                # A well-formed FolderId that names a folder which is gone (deleted, emptied by
                # EmptyFolder DeleteSubFolders): Exchange answers ErrorItemNotFound, not
                # ErrorFolderNotFound ([MS-OXWSFOLD] S05_TC01 R367). A distinguished name that does
                # not resolve keeps ErrorFolderNotFound.
                code = ITEM_NOT_FOUND
            return response_message("GetFolder", "Error", code, "<m:Folders/>")
        rendered = serialize_folder(ctx.session, folder, shape, extra, extended)
        folders = f"<m:Folders>{rendered}</m:Folders>"
        return response_message("GetFolder", "Success", "NoError", folders)

    elements = _requested_folder_elements(ctx.request)
    messages = answer_ids("GetFolder", elements, answer, "<m:Folders/>")
    return operation_response("GetFolder", messages)
