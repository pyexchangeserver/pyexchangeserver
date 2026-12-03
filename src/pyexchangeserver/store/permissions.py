"""Folder ACL read/write: Exchange-role-shaped, deliberately minimal.

Backs the ``pyexchange-admin get/set-folder-permission`` commands, which stand
in for Exchange's ``Get/Set-MailboxFolderPermission`` cmdlets in the MS-ASCMD
Interop-TestSuites SUT-control scripts (``interop/sut-scripts/``). Scope is
exactly what those callers need: store one access-rights role name per
(folder, grantee) and read it back, with Exchange's implicit defaults when no
row exists. Consumed (Phase 5) at the EWS authorization chokepoint
(`ews/access.py:AccessContext.resolve`, for cross-mailbox folder access) and by
real GetUserAvailability free/busy (C3), which reads the target calendar's
``"default"`` grantee through :func:`get_folder_permission` and withholds data
on ``"None"``.
"""

from __future__ import annotations

from collections.abc import Sequence

from sqlalchemy import select
from sqlalchemy.orm import Session

from .models import Folder, FolderPermission
from .special_folders import SpecialFolder

#: The sentinel grantee for a folder's Default principal — the entry Exchange's
#: ``Get/Set-MailboxFolderPermission -User Default`` reads and writes.
DEFAULT_GRANTEE = "default"

#: Exchange folder-permission role names ([MS-OXCPERM] §2.2.2.3 profiles as
#: surfaced by the *-MailboxFolderPermission cmdlets), plus the two
#: calendar-only free/busy pseudo-roles. Stored verbatim in this casing.
ACCESS_RIGHTS_ROLES: tuple[str, ...] = (
    "None",
    "AvailabilityOnly",
    "LimitedDetails",
    "Contributor",
    "Reviewer",
    "NonEditingAuthor",
    "Author",
    "PublishingAuthor",
    "Editor",
    "PublishingEditor",
    "Owner",
)

_CANONICAL_ROLE = {role.lower(): role for role in ACCESS_RIGHTS_ROLES}


def normalize_access_rights(value: str) -> str:
    """Map a role name (any casing) to its canonical form, or raise ValueError."""
    role = _CANONICAL_ROLE.get(value.strip().lower())
    if role is None:
        raise ValueError(
            f"unknown access-rights role {value!r}; expected one of: "
            + ", ".join(ACCESS_RIGHTS_ROLES)
        )
    return role


def normalize_grantee(value: str) -> str:
    """Canonicalize a grantee: ``"Default"`` (any case) or an SMTP address."""
    grantee = value.strip().lower()
    if not grantee:
        raise ValueError("grantee must not be empty")
    return grantee


def implicit_access_rights(folder: Folder, grantee: str) -> str:
    """Exchange's defaults when no explicit ACL entry exists.

    The Default principal holds ``AvailabilityOnly`` on the Calendar folder
    (free/busy visible to authenticated users, Exchange 2013+) and ``None``
    everywhere else; named grantees start with no access.
    """
    if grantee == DEFAULT_GRANTEE and folder.special_role == SpecialFolder.CALENDAR:
        return "AvailabilityOnly"
    return "None"


def _entry(session: Session, folder: Folder, grantee: str) -> FolderPermission | None:
    return session.scalar(
        select(FolderPermission).where(
            FolderPermission.folder_id == folder.id, FolderPermission.grantee == grantee
        )
    )


def get_folder_permission(session: Session, folder: Folder, grantee: str = DEFAULT_GRANTEE) -> str:
    """The grantee's access-rights role on the folder (stored, else implicit)."""
    entry = _entry(session, folder, grantee)
    return entry.access_rights if entry is not None else implicit_access_rights(folder, grantee)


def _parent_folder(session: Session, folder: Folder) -> Folder | None:
    if folder.parent_fid is None:
        return None
    return session.scalar(
        select(Folder).where(
            Folder.mailbox_id == folder.mailbox_id, Folder.fid == folder.parent_fid
        )
    )


def effective_folder_role(session: Session, folder: Folder, grantee: str) -> str:
    """The grantee's *effective* role on a folder, inheriting down the hierarchy.

    Exchange copies a parent folder's permissions onto a subfolder when the
    subfolder is created; we model that equivalently at read time by resolving
    the explicit ACL entry on the folder itself or — absent one — its nearest
    ancestor. Returns that entry's role, or the folder's own implicit default
    (:func:`implicit_access_rights`) when no ancestor carries an entry. This is
    the role the cross-mailbox authorization chokepoint
    (:meth:`pyexchangeserver.ews.access.AccessContext.resolve`) tests, so an
    Owner on a shared folder reaches the subfolders created beneath it.
    """
    current: Folder | None = folder
    while current is not None:
        entry = _entry(session, current, grantee)
        if entry is not None:
            return entry.access_rights
        current = _parent_folder(session, current)
    return implicit_access_rights(folder, grantee)


def list_folder_permissions(session: Session, folder: Folder) -> Sequence[FolderPermission]:
    """The folder's explicit ACL entries, in insertion order (stable id order)."""
    return session.scalars(
        select(FolderPermission)
        .where(FolderPermission.folder_id == folder.id)
        .order_by(FolderPermission.id)
    ).all()


#: [MS-OXWSDLGM] DelegateFolderPermissionLevelType — the coarse levels a delegate
#: permission is set/reported as. The first four map straight onto Exchange roles;
#: any stored role outside them reports as ``Custom``.
_DELEGATE_LEVEL_BY_ROLE = {
    "None": "None",
    "Reviewer": "Reviewer",
    "Author": "Author",
    "Editor": "Editor",
}
_ROLE_BY_DELEGATE_LEVEL = {
    level.lower(): level for level in ("None", "Reviewer", "Author", "Editor")
}


def delegate_level(role: str) -> str:
    """The [MS-OXWSDLGM] permission level to report for a stored Exchange role.

    None/Reviewer/Author/Editor map through; every other role (PublishingEditor,
    Owner, AvailabilityOnly, …) reports as ``Custom``.
    """
    return _DELEGATE_LEVEL_BY_ROLE.get(normalize_access_rights(role), "Custom")


def role_for_delegate_level(level: str) -> str:
    """The stored Exchange role for a DLGM permission level (the inverse of the
    four canonical mappings). ``Custom`` has no single role and is rejected — a
    caller wanting Custom must set the concrete role via set-folder-permission.
    """
    role = _ROLE_BY_DELEGATE_LEVEL.get(level.strip().lower())
    if role is None:
        raise ValueError(
            f"delegate level {level!r} has no single role; use None/Reviewer/Author/Editor"
        )
    return role


def set_folder_permission(
    session: Session, folder: Folder, access_rights: str, grantee: str = DEFAULT_GRANTEE
) -> FolderPermission:
    """Upsert the grantee's ACL entry; ``access_rights`` must be a known role.

    Always writes an explicit row — setting a value equal to the implicit
    default still pins it, matching cmdlet behaviour (an entry appears).
    """
    role = normalize_access_rights(access_rights)
    entry = _entry(session, folder, grantee)
    if entry is None:
        entry = FolderPermission(folder_id=folder.id, grantee=grantee, access_rights=role)
        session.add(entry)
    else:
        entry.access_rights = role
    session.flush()
    return entry


def clear_folder_permission(session: Session, folder: Folder, grantee: str) -> bool:
    """Delete the grantee's ACL entry on the folder; return whether one existed."""
    entry = _entry(session, folder, grantee)
    if entry is None:
        return False
    session.delete(entry)
    session.flush()
    return True
