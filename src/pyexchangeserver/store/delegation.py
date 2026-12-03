"""Delegate-grant CRUD — the mailbox-level half of [MS-OXWSDLGM].

Protocol-agnostic, like the rest of :mod:`pyexchangeserver.store`. This module
manages the :class:`DelegateGrant` relationship and its flags; the per-folder
access levels a delegate holds are ordinary :class:`FolderPermission` rows (see
:mod:`.permissions`), written under the delegate's lowercased primary SMTP. The
admin CLI and, in Phase 5, the EWS delegate-management operations call these.
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from .models import DelegateGrant, Mailbox, User


def get_delegate(
    session: Session, grantor_mailbox_id: int, grantee_user_id: int
) -> DelegateGrant | None:
    """The grant for one (grantor mailbox, delegate) pair, or None."""
    return session.scalar(
        select(DelegateGrant).where(
            DelegateGrant.grantor_mailbox_id == grantor_mailbox_id,
            DelegateGrant.grantee_user_id == grantee_user_id,
        )
    )


def list_delegates(session: Session, grantor_mailbox_id: int) -> list[DelegateGrant]:
    """Every delegate grant on a mailbox, oldest first."""
    return list(
        session.scalars(
            select(DelegateGrant)
            .where(DelegateGrant.grantor_mailbox_id == grantor_mailbox_id)
            .order_by(DelegateGrant.id)
        )
    )


def set_delegate(
    session: Session,
    grantor_mailbox: Mailbox,
    grantee_user: User,
    *,
    view_private_items: bool = False,
    receive_copies_of_meeting_messages: bool = False,
    can_send_on_behalf: bool = True,
    can_impersonate: bool = False,
) -> DelegateGrant:
    """Upsert the delegate relationship and its flags.

    Idempotent on the (grantor, grantee) unique key: an existing grant has its
    flags overwritten. Per-folder access is set separately via
    :func:`pyexchangeserver.store.permissions.set_folder_permission`.
    """
    grant = get_delegate(session, grantor_mailbox.id, grantee_user.id)
    if grant is None:
        grant = DelegateGrant(
            grantor_mailbox_id=grantor_mailbox.id, grantee_user_id=grantee_user.id
        )
        session.add(grant)
    grant.view_private_items = view_private_items
    grant.receive_copies_of_meeting_messages = receive_copies_of_meeting_messages
    grant.can_send_on_behalf = can_send_on_behalf
    grant.can_impersonate = can_impersonate
    session.flush()
    return grant


def remove_delegate(session: Session, grantor_mailbox_id: int, grantee_user_id: int) -> bool:
    """Delete a delegate grant; return whether one existed.

    The delegate's :class:`FolderPermission` rows are left to the caller (the DLGM RemoveDelegate
    handler clears them in the same transaction, ``clear_folder_permission``); the admin CLI
    removes the mailbox-level grant only.
    """
    grant = get_delegate(session, grantor_mailbox_id, grantee_user_id)
    if grant is None:
        return False
    session.delete(grant)
    session.flush()
    return True
