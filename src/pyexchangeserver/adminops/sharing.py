"""Sharing a mailbox: delegates and folder permissions.

The CLI (``add-delegate``, ``remove-delegate``, ``list-delegates``, ``get-folder-permission``,
``set-folder-permission``) and the Users panel go through these functions. ``strict=True`` is what
the web asks for: the delegate and the grantee of a folder permission are real, active accounts
of this server (the form takes a picker, never a free address) and nobody shares with themselves.
The CLI leaves ``strict`` off and works as it always did. Every change writes one audit row in the
caller's transaction. Only flags, roles and addresses are read; nothing from an item.
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..store import (
    DelegateGrant,
    Folder,
    FolderPermission,
    Mailbox,
    SpecialFolder,
    User,
    get_folder_permission,
    list_delegates,
    normalize_access_rights,
    normalize_grantee,
    remove_delegate,
    set_delegate,
    set_folder_permission,
)
from ..store.permissions import ACCESS_RIGHTS_ROLES, DEFAULT_GRANTEE
from ..store.service import folder_by_role
from . import audit
from .accounts import AccountError
from .audit import CLI, Actor

#: The folders the panel offers (roles the person sees in every client).
SHARED_ROLES = (
    SpecialFolder.INBOX,
    SpecialFolder.CALENDAR,
    SpecialFolder.CONTACTS,
    SpecialFolder.TASKS,
    SpecialFolder.NOTES,
    SpecialFolder.SENT,
    SpecialFolder.DRAFTS,
)
ROLES = ACCESS_RIGHTS_ROLES


@dataclass(frozen=True)
class DelegateRow:
    user_id: int
    address: str
    display_name: str
    can_send_on_behalf: bool
    can_impersonate: bool
    view_private_items: bool
    receive_copies: bool


@dataclass(frozen=True)
class PermissionRow:
    folder: str
    grantee: str
    role: str


@dataclass(frozen=True)
class Candidate:
    user_id: int
    address: str
    display_name: str


def _mailbox_of(user: User) -> Mailbox:
    if user.mailbox is None:
        raise AccountError(f"{user.primary_address} has no mailbox.")
    return user.mailbox


def delegates_of(session: Session, grantor: User) -> list[DelegateRow]:
    mailbox = _mailbox_of(grantor)
    rows: list[DelegateRow] = []
    for grant in list_delegates(session, mailbox.id):
        who = session.get(User, grant.grantee_user_id)
        rows.append(
            DelegateRow(
                grant.grantee_user_id,
                who.primary_address if who else f"user:{grant.grantee_user_id}",
                who.display_name if who else "",
                grant.can_send_on_behalf,
                grant.can_impersonate,
                grant.view_private_items,
                grant.receive_copies_of_meeting_messages,
            )
        )
    return rows


def candidates(
    session: Session, grantor_id: int, *, skip_delegates: bool = True
) -> list[Candidate]:
    """The accounts the picker offers: active, a User mailbox, not the grantor and, for the
    delegate picker, not a delegate already."""
    query = (
        select(User)
        .join(Mailbox, Mailbox.owner_user_id == User.id)
        .where(User.is_active.is_(True), Mailbox.mailbox_type == "User", User.id != grantor_id)
        .order_by(func.lower(User.primary_address))
    )
    if skip_delegates:
        mine = select(Mailbox.id).where(Mailbox.owner_user_id == grantor_id)
        query = query.where(
            User.id.not_in(
                select(DelegateGrant.grantee_user_id).where(
                    DelegateGrant.grantor_mailbox_id.in_(mine)
                )
            )
        )
    return [Candidate(u.id, u.primary_address, u.display_name) for u in session.scalars(query)]


def _check_grantee(grantor: User, grantee: User, strict: bool) -> None:
    if not strict:
        return
    if grantee.id == grantor.id:
        raise AccountError("An account cannot share with itself.")
    if not grantee.is_active or grantee.mailbox is None or grantee.mailbox.mailbox_type != "User":
        raise AccountError("Choose an active account that can sign in.")


def add_delegate(
    session: Session,
    grantor: User,
    grantee: User,
    *,
    view_private_items: bool = False,
    receive_copies: bool = False,
    can_send_on_behalf: bool = True,
    can_impersonate: bool = False,
    strict: bool = False,
    actor: Actor = CLI,
) -> DelegateGrant:
    """Make ``grantee`` a delegate of ``grantor``'s mailbox, or change the flags of the grant."""
    mailbox = _mailbox_of(grantor)
    _check_grantee(grantor, grantee, strict)
    grant = set_delegate(
        session,
        mailbox,
        grantee,
        view_private_items=view_private_items,
        receive_copies_of_meeting_messages=receive_copies,
        can_send_on_behalf=can_send_on_behalf,
        can_impersonate=can_impersonate,
    )
    audit.record(
        session,
        action="delegate-set",
        actor=actor.address,
        actor_id=actor.id,
        ip=actor.ip,
        target=grantor.primary_address,
        detail={
            "delegate": grantee.primary_address,
            "send_on_behalf": can_send_on_behalf,
            "impersonate": can_impersonate,
            "view_private": view_private_items,
            "receive_copies": receive_copies,
        },
    )
    return grant


def drop_delegate(session: Session, grantor: User, grantee: User, *, actor: Actor = CLI) -> bool:
    """Take the grant away (``False`` when there was none). Their folder permissions stay: they
    are a separate list below."""
    mailbox = _mailbox_of(grantor)
    removed = remove_delegate(session, mailbox.id, grantee.id)
    if removed:
        audit.record(
            session,
            action="delegate-remove",
            actor=actor.address,
            actor_id=actor.id,
            ip=actor.ip,
            target=grantor.primary_address,
            detail={"delegate": grantee.primary_address},
        )
    return removed


def folders_of(session: Session, user: User) -> list[tuple[SpecialFolder, Folder]]:
    mailbox = _mailbox_of(user)
    found = []
    for role in SHARED_ROLES:
        folder = folder_by_role(session, mailbox.id, role)
        if folder is not None:
            found.append((role, folder))
    return found


def permission_rows(session: Session, user: User) -> list[PermissionRow]:
    """Every explicit entry on the account's shared folders, and the Default entry of each folder
    (stored or implicit), folder by folder."""
    rows: list[PermissionRow] = []
    for role, folder in folders_of(session, user):
        rows.append(
            PermissionRow(role.value, DEFAULT_GRANTEE, get_folder_permission(session, folder))
        )
        for entry in session.scalars(
            select(FolderPermission)
            .where(
                FolderPermission.folder_id == folder.id, FolderPermission.grantee != DEFAULT_GRANTEE
            )
            .order_by(FolderPermission.grantee)
        ):
            rows.append(PermissionRow(role.value, entry.grantee, entry.access_rights))
    return rows


def folder_for(session: Session, user: User, role: str, *, strict: bool = False) -> Folder:
    mailbox = _mailbox_of(user)
    try:
        wanted = SpecialFolder(role)
    except ValueError:
        raise AccountError("Choose one of the listed folders.") from None
    if strict and wanted not in SHARED_ROLES:
        raise AccountError("Choose one of the listed folders.")
    folder = folder_by_role(session, mailbox.id, wanted)
    if folder is None:
        raise AccountError(f"This mailbox has no {role} folder.")
    return folder


def get_permission(session: Session, user: User, role: str, grantee: str) -> str:
    return get_folder_permission(
        session, folder_for(session, user, role), normalize_grantee(grantee)
    )


def set_permission(
    session: Session,
    user: User,
    role: str,
    grantee: str,
    access_rights: str,
    *,
    strict: bool = False,
    actor: Actor = CLI,
) -> str:
    """Set ``grantee``'s role on the folder; returns the canonical role. ``strict``: the grantee is
    ``Default`` or the primary address of an active account that is not ``user``."""
    try:
        who = normalize_grantee(grantee)
        rights = normalize_access_rights(access_rights)
    except ValueError as error:
        raise AccountError(str(error)) from None
    folder = folder_for(session, user, role, strict=strict)
    if strict and who != DEFAULT_GRANTEE:
        found = session.scalar(select(User).where(func.lower(User.primary_address) == who))
        if found is None:
            raise AccountError("Choose an account of this server, or Default.")
        _check_grantee(user, found, True)
    set_folder_permission(session, folder, rights, grantee=who)
    audit.record(
        session,
        action="folder-permission-set",
        actor=actor.address,
        actor_id=actor.id,
        ip=actor.ip,
        target=user.primary_address,
        detail={"folder": role, "grantee": who, "role": rights},
    )
    return rights
