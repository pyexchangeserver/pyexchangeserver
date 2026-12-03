"""CreateFolder ([MS-OXWSFOLD] §3.1.4.2) — create folders under a parent.

macOS creates its account folders with this operation, so it is the key
hierarchy write. The request carries one m:ParentFolderId shared by the whole
batch and one typed element per new folder; batch semantics still apply per
folder, so an unresolvable parent fails each requested folder
(ErrorFolderNotFound) rather than faulting the request. The folder class comes
from the concrete element name (t:CalendarFolder -> IPF.Appointment, ...)
unless an explicit t:FolderClass overrides it; a plain t:Folder defaults to
IPF.Note. An optional t:PermissionSet ([MS-OXWSFOLD] §2.2.4.14) grants named
users folder-ACL roles, persisted per grantee (:mod:`..permission_set`). The new
folder is returned IdOnly — the FolderId/ChangeKey pair the client reads back. A name a sibling
already has (ignoring case) is ErrorFolderExists. A t:DistinguishedFolderId in the folder body
names the distinguished folder being made (:data:`_BODY_DISTINGUISHED_NAMES`): ErrorFolderExists
when the mailbox has it, otherwise it is created with that role. A t:ExtendedProperty in the body
is ErrorFolderSavePropertyError -- folders store none -- rather than silently dropped.
"""

from __future__ import annotations

from xml.etree.ElementTree import Element

from ...store import Folder, child_folder_named, create_folder
from ...store.permissions import set_folder_permission
from ...store.service import folder_by_role
from ...store.special_folders import CREATABLE_ROLES, SPEC_BY_ROLE
from ..access import Right
from ..folders import DISTINGUISHED_ROLE_BY_NAME, folder_for_reference
from ..permission_set import parse_permission_set
from ..serializers import serialize_folder
from ..soap import first_child, local_name, operation_response, response_message
from .base import EwsContext, operation

#: Folder class implied by the concrete element name ([MS-OXWSFOLD] §2.2.4).
#: Anything else (t:SearchFolder, a stray element) is unsupported.
_FOLDER_CLASS_BY_ELEMENT: dict[str, str] = {
    "Folder": "IPF.Note",
    "CalendarFolder": "IPF.Appointment",
    "ContactsFolder": "IPF.Contact",
    "TasksFolder": "IPF.Task",
}


def _parent(ctx: EwsContext) -> Folder | None:
    """Resolve m:ParentFolderId's DistinguishedFolderId/FolderId child, or None.

    Creating a subfolder is a WRITE on the parent, so a cross-mailbox parent (a
    folder shared with the caller) is authorized for WRITE through the folder ACL.
    """
    node = first_child(ctx.request, "ParentFolderId")
    if node is None:
        return None
    target = next(iter(node), None)
    if target is None:
        return None
    return folder_for_reference(
        ctx.session, ctx.mailbox, target, access=ctx.access, right=Right.WRITE
    )


#: The distinguished folders a client may create by naming them in the folder body
#: ([MS-OXWSFOLD] 2.2.4.5: "This element only supports conversationhistory, adminauditlogs, and
#: recoverableitemsroot"). One that already exists is ErrorFolderExists; one this server can make
#: on demand (``CREATABLE_ROLES``) is made; anything else is refused.
_BODY_DISTINGUISHED_NAMES = frozenset(
    {"conversationhistory", "adminauditlogs", "recoverableitemsroot"}
)


#: Folder elements a client may never set: "MUST be read-only for a client and is returned only in
#: a response" ([MS-OXWSFOLD] 2.2.4.1 TotalCount / ChildFolderCount / ManagedFolderInformation /
#: EffectiveRights; [MS-OXWSMTGS] R1338 SharingEffectiveRights). A request that carries one is
#: ErrorInvalidPropertySet, and nothing is created.
_READ_ONLY_FOLDER_ELEMENTS = (
    "TotalCount",
    "ChildFolderCount",
    "ManagedFolderInformation",
    "EffectiveRights",
    "SharingEffectiveRights",
)


def _create_one(ctx: EwsContext, element: Element, parent: Folder) -> str:
    """Create one requested folder; return its m:CreateFolderResponseMessage."""
    default_class = _FOLDER_CLASS_BY_ELEMENT.get(local_name(element.tag))
    if default_class is None:
        return response_message("CreateFolder", "Error", "ErrorInvalidArgument", "<m:Folders/>")
    if any(first_child(element, name) is not None for name in _READ_ONLY_FOLDER_ELEMENTS):
        return response_message("CreateFolder", "Error", "ErrorInvalidPropertySet", "<m:Folders/>")
    if first_child(element, "ExtendedProperty") is not None:
        # Folders carry no stored extended properties (only the computed ones, which are not the
        # client's to set), so a request to set some cannot be honoured -- refused, not dropped.
        return response_message(
            "CreateFolder", "Error", "ErrorFolderSavePropertyError", "<m:Folders/>"
        )
    name_el = first_child(element, "DisplayName")
    display_name = (name_el.text or "").strip() if name_el is not None else ""
    if not display_name:
        return response_message(
            "CreateFolder", "Error", "ErrorRequiredPropertyMissing", "<m:Folders/>"
        )
    if child_folder_named(ctx.session, parent.mailbox_id, parent.fid, display_name) is not None:
        # [MS-OXWSFOLD] 3.1.4.2: "Trying to create a folder that already exists results in an
        # error" -- a retried CreateFolder must not leave two (EAS FolderCreate refuses it too).
        return response_message("CreateFolder", "Error", "ErrorFolderExists", "<m:Folders/>")
    class_el = first_child(element, "FolderClass")
    folder_class = (class_el.text or "").strip() if class_el is not None else ""
    special_role: str | None = None
    identity = first_child(element, "DistinguishedFolderId")
    if identity is not None:
        # The client is making THE folder of that name (create-if-missing, as Skype does for
        # Conversation History). It exists already -> ErrorFolderExists; it is one we can make ->
        # made, with its role; otherwise it is not something a body can name.
        name = (identity.text or "").strip().lower()
        role = DISTINGUISHED_ROLE_BY_NAME.get(name)
        if role is None or name not in _BODY_DISTINGUISHED_NAMES:
            return response_message("CreateFolder", "Error", "ErrorInvalidArgument", "<m:Folders/>")
        if folder_by_role(ctx.session, parent.mailbox_id, role) is not None:
            return response_message("CreateFolder", "Error", "ErrorFolderExists", "<m:Folders/>")
        if role not in CREATABLE_ROLES:
            return response_message("CreateFolder", "Error", "ErrorInvalidArgument", "<m:Folders/>")
        special_role = role.value
        folder_class = folder_class or SPEC_BY_ROLE[role].folder_class
    # The subfolder is created in the PARENT's mailbox — for a shared parent that
    # is the folder owner's, not the caller's — so its FolderId embeds the right
    # mailbox and it inherits the parent's ACL for effective-role resolution.
    folder = create_folder(
        ctx.session,
        mailbox_id=parent.mailbox_id,
        parent_fid=parent.fid,
        display_name=display_name,
        folder_class=folder_class or default_class,
        special_role=special_role,
    )
    for grantee, role in parse_permission_set(element):
        set_folder_permission(ctx.session, folder, role, grantee)
    folders = f"<m:Folders>{serialize_folder(ctx.session, folder, 'IdOnly')}</m:Folders>"
    return response_message("CreateFolder", "Success", "NoError", folders)


@operation("CreateFolder")
def handle_create_folder(ctx: EwsContext) -> str:
    parent = _parent(ctx)
    folders_node = first_child(ctx.request, "Folders")
    messages: list[str] = []
    for child in folders_node if folders_node is not None else ():
        if parent is None:
            messages.append(
                response_message("CreateFolder", "Error", "ErrorFolderNotFound", "<m:Folders/>")
            )
            continue
        messages.append(_create_one(ctx, child, parent))
    return operation_response("CreateFolder", messages)
