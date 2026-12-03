"""UpdateFolder ([MS-OXWSFOLD] §3.1.4.8) — apply field-level changes to folders.

Two fields are honored, both via t:SetFolderField: folder:DisplayName (a rename) and
folder:FolderClass (the container class; any non-empty class, custom ones included). A rename to
an empty name is ErrorInvalidArgument, to a name a sibling has ErrorFolderExists. A distinguished
folder (Inbox, Tasks, ...) is renamed like any other: Exchange identifies a default folder by
role, never by name, EWS has no rule that it keeps its name (EAS FolderUpdate's Status 2 is EAS's
own), and macOS Reminders syncs the name of its default list by sending exactly this. Its folder
class IS fixed -- re-classing one is ErrorAccessDenied. Any other FieldURI or directive fails that
FolderChange with ErrorInvalidPropertySet rather than faulting the request,
mirroring UpdateItem's allow-list. A change description whose typed folder lists
more than one property fails with ErrorIncorrectUpdatePropertyCount ([MS-OXWSCDATA]
2.2.5.24: "each change description ... MUST list only one property"). All fields of
one FolderChange are computed before anything is written (atomic per FolderChange), and one
:func:`pyexchangeserver.store.update_folder` call bumps a single ChangeKey
covering the whole change; the folder is returned IdOnly carrying it. The FolderId's ChangeKey
is judged strictly (:func:`..folders.change_key_conflicts`) unless the request says
``ConflictResolution="AlwaysOverwrite"``.
"""

from __future__ import annotations

from xml.etree.ElementTree import Element

from ...store import DistinguishedFolderError, child_folder_named, update_folder
from ..access import Right
from ..folders import change_key_conflicts, folder_for_reference
from ..idcodes import folder_reference_error
from ..serializers import serialize_folder
from ..soap import first_child, local_name, operation_response, response_message
from .base import EwsContext, operation


class _UnsupportedFieldError(Exception):
    """An update names a FieldURI outside the allow-list, or is malformed."""


class _IncorrectPropertyCountError(Exception):
    """A change description lists more than one property to update."""


class _InvalidValueError(Exception):
    """A property's new value is unusable (an empty name or class)."""


#: SetFolderField FieldURI -> (the typed folder's child element, the folder column it sets).
_UPDATABLE_FIELDS: dict[str, tuple[str, str]] = {
    "folder:DisplayName": ("DisplayName", "display_name"),
    "folder:FolderClass": ("FolderClass", "folder_class"),
}


def _field_change(directive: Element) -> tuple[str, str]:
    """``(column, new value)`` carried by one t:SetFolderField.

    The value sits in the directive's typed folder element (t:Folder, t:CalendarFolder, ...) --
    the child that is not the t:FieldURI path -- under the element the FieldURI names. An empty
    value (after trimming) is refused: a folder keeps a name and a class.
    """
    field = first_child(directive, "FieldURI")
    target = _UPDATABLE_FIELDS.get(field.get("FieldURI", "") if field is not None else "")
    if target is None:
        raise _UnsupportedFieldError
    element_name, column = target
    typed = next((child for child in directive if local_name(child.tag) != "FieldURI"), None)
    if typed is None:
        raise _UnsupportedFieldError
    if len(typed) > 1:
        raise _IncorrectPropertyCountError
    value = first_child(typed, element_name)
    if value is None:
        raise _UnsupportedFieldError
    text = (value.text or "").strip()
    if not text:
        raise _InvalidValueError
    return column, text


def _changes_for(updates: Element) -> dict[str, object]:
    """The accumulated column changes for one t:Updates element.

    Raises :class:`_UnsupportedFieldError` for anything outside the allow-list,
    including t:DeleteFolderField/t:AppendToFolderField — no mapped folder
    field supports either.
    """
    changes: dict[str, object] = {}
    for directive in updates:
        if local_name(directive.tag) != "SetFolderField":
            raise _UnsupportedFieldError
        column, value = _field_change(directive)
        changes[column] = value
    return changes


def _apply_folder_change(ctx: EwsContext, change: Element) -> str:
    """Apply one t:FolderChange; return its m:UpdateFolderResponseMessage."""
    target = next(
        (
            child
            for child in change
            if local_name(child.tag) in ("DistinguishedFolderId", "FolderId")
        ),
        None,
    )
    folder = (
        folder_for_reference(ctx.session, ctx.mailbox, target, access=ctx.access, right=Right.WRITE)
        if target is not None
        else None
    )
    if folder is None:
        return response_message(
            "UpdateFolder", "Error", folder_reference_error(target), "<m:Folders/>"
        )
    # (UpdateFolderType declares no ConflictResolution; one a client sends anyway is honoured the
    # way UpdateItem's is -- only AlwaysOverwrite lifts the strict ChangeKey rule.)
    if change_key_conflicts(target, folder.change_number, ctx.request.get("ConflictResolution")):
        return response_message(
            "UpdateFolder", "Error", "ErrorIrresolvableConflict", "<m:Folders/>"
        )
    updates = first_child(change, "Updates")
    try:
        changes = _changes_for(updates) if updates is not None else {}
    except _IncorrectPropertyCountError:
        return response_message(
            "UpdateFolder", "Error", "ErrorIncorrectUpdatePropertyCount", "<m:Folders/>"
        )
    except _UnsupportedFieldError:
        return response_message("UpdateFolder", "Error", "ErrorInvalidPropertySet", "<m:Folders/>")
    except _InvalidValueError:
        return response_message("UpdateFolder", "Error", "ErrorInvalidArgument", "<m:Folders/>")
    new_name = changes.get("display_name")
    if (
        isinstance(new_name, str)
        and folder.parent_fid is not None
        and child_folder_named(
            ctx.session, folder.mailbox_id, folder.parent_fid, new_name, exclude_fid=folder.fid
        )
        is not None
    ):
        # ErrorFolderExists: no two siblings share a name -- a distinguished folder's rename
        # included (the Inbox cannot become "Sent Items") -- while a case-only rename of this
        # folder is fine (it is not its own sibling).
        return response_message("UpdateFolder", "Error", "ErrorFolderExists", "<m:Folders/>")
    try:
        update_folder(ctx.session, folder, **changes)
    except DistinguishedFolderError:
        # Only a re-class reaches here (store.update_folder allows a rename): Calendar as an
        # IPF.Note folder would break every client that binds to it. (The exact code Exchange
        # answers is UNSURE -- research 28 E7 -- ErrorAccessDenied is the one [MS-OXWSCDATA]
        # defines for "not allowed on this".)
        return response_message("UpdateFolder", "Error", "ErrorAccessDenied", "<m:Folders/>")
    folders = f"<m:Folders>{serialize_folder(ctx.session, folder, 'IdOnly')}</m:Folders>"
    return response_message("UpdateFolder", "Success", "NoError", folders)


@operation("UpdateFolder")
def handle_update_folder(ctx: EwsContext) -> str:
    folder_changes = first_child(ctx.request, "FolderChanges")
    messages = [
        _apply_folder_change(ctx, change)
        for change in (folder_changes if folder_changes is not None else ())
        if local_name(change.tag) == "FolderChange"
    ]
    return operation_response("UpdateFolder", messages)
