"""[MS-OXWSFOLD] PermissionSet ⇄ stored folder-ACL role translation.

CreateFolder parses a ``<t:PermissionSet>`` into per-grantee role rows; GetFolder
serializes the stored rows back for a ``folder:PermissionSet`` request. The store
keeps one Exchange role per (folder, grantee) — the deliberately minimal ACL
model in :mod:`pyexchangeserver.store.permissions` — while the wire carries a
``t:PermissionType`` with a coarse ``PermissionLevel`` plus, for the ``Custom``
level, the individual ``BasePermissionType`` rights. This module is the one place
that maps between the two.

The role⇄rights table below is the standard Exchange folder-permission profile
set ([MS-OXCPERM] §2.2.2.3 as surfaced by ``*-MailboxFolderPermission``): each
role fixes the boolean rights, the Edit/Delete action scope, and the read scope.
Parsing a non-``Custom`` level maps its name straight to a role; a ``Custom``
bundle matches the table exactly where it can, else collapses to the nearest role
by capability so the authorization chokepoint still applies a sensible level.
"""

from __future__ import annotations

from xml.etree.ElementTree import Element
from xml.sax.saxutils import escape
from zlib import crc32

from sqlalchemy.orm import Session

from ..store import Folder, user_by_address
from ..store.permissions import (
    DEFAULT_GRANTEE,
    get_folder_permission,
    list_folder_permissions,
    normalize_grantee,
)
from .soap import first_child, local_name

#: The Anonymous principal's grantee sentinel (sibling of
#: :data:`~pyexchangeserver.store.permissions.DEFAULT_GRANTEE`). Exchange reports
#: a Default and an Anonymous permission on every folder; neither is a real login.
ANONYMOUS_GRANTEE = "anonymous"

#: Role → the eight BasePermissionType rights it profiles:
#: (CanCreateItems, CanCreateSubFolders, IsFolderOwner, IsFolderVisible,
#:  IsFolderContact, EditItems, DeleteItems, ReadItems).
_RIGHTS_BY_ROLE: dict[str, tuple[bool, bool, bool, bool, bool, str, str, str]] = {
    "None": (False, False, False, False, False, "None", "None", "None"),
    "Owner": (True, True, True, True, True, "All", "All", "FullDetails"),
    "PublishingEditor": (True, True, False, True, False, "All", "All", "FullDetails"),
    "Editor": (True, False, False, True, False, "All", "All", "FullDetails"),
    "PublishingAuthor": (True, True, False, True, False, "Owned", "Owned", "FullDetails"),
    "Author": (True, False, False, True, False, "Owned", "Owned", "FullDetails"),
    "NonEditingAuthor": (True, False, False, True, False, "None", "Owned", "FullDetails"),
    "Reviewer": (False, False, False, True, False, "None", "None", "FullDetails"),
    "Contributor": (True, False, False, True, False, "None", "None", "None"),
}

#: Store role → PermissionLevelType enum value ([MS-OXWSFOLD] §2.2.5.3). The store
#: name equals the enum value except NonEditingAuthor; the two free/busy pseudo
#: roles have no level and report as Custom.
_LEVEL_BY_ROLE: dict[str, str] = {
    "None": "None",
    "Owner": "Owner",
    "PublishingEditor": "PublishingEditor",
    "Editor": "Editor",
    "PublishingAuthor": "PublishingAuthor",
    "Author": "Author",
    "NonEditingAuthor": "NoneditingAuthor",
    "Reviewer": "Reviewer",
    "Contributor": "Contributor",
}

#: PermissionLevelType enum value (lowercased) → store role (the inverse; Custom
#: has no single role and is derived from the individual rights instead).
_ROLE_BY_LEVEL: dict[str, str] = {level.lower(): role for role, level in _LEVEL_BY_ROLE.items()}

#: Exact rights tuple → role, for a Custom bundle that profiles a named level.
_ROLE_BY_RIGHTS: dict[tuple[bool, bool, bool, bool, bool, str, str, str], str] = {
    rights: role for role, rights in _RIGHTS_BY_ROLE.items()
}


# --------------------------------------------------------------------------- #
# Parse (CreateFolder request → stored roles)
# --------------------------------------------------------------------------- #


def _bool_child(permission: Element, name: str) -> bool:
    child = first_child(permission, name)
    return child is not None and (child.text or "").strip().lower() == "true"


def _text_child(permission: Element, name: str, default: str) -> str:
    child = first_child(permission, name)
    value = (child.text or "").strip() if child is not None else ""
    return value or default


def _grantee(permission: Element) -> str | None:
    """The grantee an ACL entry names: ``default``/``anonymous`` for a
    DistinguishedUser, else a lowercased PrimarySmtpAddress; None if neither."""
    user_id = first_child(permission, "UserId")
    if user_id is None:
        return None
    distinguished = first_child(user_id, "DistinguishedUser")
    if distinguished is not None and distinguished.text and distinguished.text.strip():
        return distinguished.text.strip().lower()
    smtp = first_child(user_id, "PrimarySmtpAddress")
    if smtp is not None and smtp.text and smtp.text.strip():
        return normalize_grantee(smtp.text)
    return None


def _coarse_role(rights: tuple[bool, bool, bool, bool, bool, str, str, str]) -> str:
    """Collapse a non-canonical Custom rights bundle to the nearest role."""
    create_items, _create_sub, _owner, _visible, _contact, edit, delete, read = rights
    if edit == "All" or delete == "All":
        return "Editor"
    if create_items and read != "None":
        return "Author"
    if create_items:
        return "Contributor"
    if read != "None":
        return "Reviewer"
    return "None"


def _role_for_permission(permission: Element) -> str:
    """The stored role one ``<t:Permission>`` maps to."""
    level_child = first_child(permission, "PermissionLevel")
    level = (level_child.text or "").strip() if level_child is not None else ""
    if level and level.lower() != "custom":
        role = _ROLE_BY_LEVEL.get(level.lower())
        if role is not None:
            return role
    rights = (
        _bool_child(permission, "CanCreateItems"),
        _bool_child(permission, "CanCreateSubFolders"),
        _bool_child(permission, "IsFolderOwner"),
        _bool_child(permission, "IsFolderVisible"),
        _bool_child(permission, "IsFolderContact"),
        _text_child(permission, "EditItems", "None"),
        _text_child(permission, "DeleteItems", "None"),
        _text_child(permission, "ReadItems", "None"),
    )
    return _ROLE_BY_RIGHTS.get(rights) or _coarse_role(rights)


def parse_permission_set(folder_element: Element) -> list[tuple[str, str]]:
    """(grantee, role) for each ``<t:Permission>`` in a folder's PermissionSet.

    Returns ``[]`` when the folder element carries no ``<t:PermissionSet>``
    (CreateFolder without one just creates the folder). A Permission missing a
    resolvable UserId is skipped.
    """
    permission_set = first_child(folder_element, "PermissionSet")
    if permission_set is None:
        return []
    permissions = first_child(permission_set, "Permissions")
    result: list[tuple[str, str]] = []
    for permission in permissions if permissions is not None else ():
        if local_name(permission.tag) != "Permission":
            continue
        grantee = _grantee(permission)
        if grantee is None:
            continue
        result.append((grantee, _role_for_permission(permission)))
    return result


# --------------------------------------------------------------------------- #
# Serialize (stored roles → GetFolder response PermissionSet)
# --------------------------------------------------------------------------- #


def _wire_bool(value: bool) -> str:
    return "true" if value else "false"


def _synthetic_sid(grantee: str) -> str:
    """A deterministic, well-formed SID string for a grantee.

    We have no Windows domain, so this is not a provisioned account SID; a stable
    non-empty string is enough — [MS-OXWSCDATA] R1298 only asserts SID is present.
    """
    return f"S-1-5-21-{crc32(grantee.encode())}"


def _distinguished_user_id(name: str) -> str:
    return f"<t:UserId><t:DistinguishedUser>{name}</t:DistinguishedUser></t:UserId>"


def _named_user_id(session: Session, grantee: str) -> str:
    user = user_by_address(session, grantee)
    display = escape((user.display_name if user is not None else "") or grantee)
    return (
        "<t:UserId>"
        f"<t:SID>{_synthetic_sid(grantee)}</t:SID>"
        f"<t:PrimarySmtpAddress>{escape(grantee)}</t:PrimarySmtpAddress>"
        f"<t:DisplayName>{display}</t:DisplayName>"
        "</t:UserId>"
    )


def _permission_xml(user_id_xml: str, role: str) -> str:
    """One ``<t:Permission>`` in schema sequence order ([MS-OXWSFOLD] §2.2.4.13
    BasePermissionType then §2.2.4.15 PermissionType): UserId leads, then the
    BasePermissionType rights, then ReadItems and PermissionLevel."""
    ci, cs, fo, fv, fc, edit, delete, read = _RIGHTS_BY_ROLE.get(role, _RIGHTS_BY_ROLE["None"])
    level = _LEVEL_BY_ROLE.get(role, "Custom")
    return (
        "<t:Permission>"
        f"{user_id_xml}"
        f"<t:CanCreateItems>{_wire_bool(ci)}</t:CanCreateItems>"
        f"<t:CanCreateSubFolders>{_wire_bool(cs)}</t:CanCreateSubFolders>"
        f"<t:IsFolderOwner>{_wire_bool(fo)}</t:IsFolderOwner>"
        f"<t:IsFolderVisible>{_wire_bool(fv)}</t:IsFolderVisible>"
        f"<t:IsFolderContact>{_wire_bool(fc)}</t:IsFolderContact>"
        f"<t:EditItems>{edit}</t:EditItems>"
        f"<t:DeleteItems>{delete}</t:DeleteItems>"
        f"<t:ReadItems>{read}</t:ReadItems>"
        f"<t:PermissionLevel>{level}</t:PermissionLevel>"
        "</t:Permission>"
    )


def serialize_permission_set(session: Session, folder: Folder) -> str:
    """The folder's ``<t:PermissionSet>``: the implicit Default and Anonymous
    principals first (as Exchange always reports), then each stored named grantee
    in insertion order."""
    permissions = [
        _permission_xml(
            _distinguished_user_id("Default"),
            get_folder_permission(session, folder, DEFAULT_GRANTEE),
        ),
        _permission_xml(
            _distinguished_user_id("Anonymous"),
            get_folder_permission(session, folder, ANONYMOUS_GRANTEE),
        ),
    ]
    for entry in list_folder_permissions(session, folder):
        if entry.grantee in (DEFAULT_GRANTEE, ANONYMOUS_GRANTEE):
            continue
        permissions.append(
            _permission_xml(_named_user_id(session, entry.grantee), entry.access_rights)
        )
    return (
        f"<t:PermissionSet><t:Permissions>{''.join(permissions)}</t:Permissions></t:PermissionSet>"
    )
