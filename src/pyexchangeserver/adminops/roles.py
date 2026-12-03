"""The admin role: a flag on a real mailbox account of this server.

The web grants the role to an existing, active account of mailbox type User **with two-step on**
(``strict=True``): that proves the holder can really sign in, and a transfer can then never leave
the server without a working admin. The command line is the recovery path and grants anyone
(``strict=False``). The last active admin can be neither revoked nor disabled nor deleted
(:func:`guard_last_admin`). Every change writes an audit row in the caller's transaction.
"""

from __future__ import annotations

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from ..store import user_by_address
from ..store.models import Mailbox, User, WebSession, WebTotp
from . import audit, notices
from .audit import CLI, Actor


class RoleError(Exception):
    """A role change that is refused; the message says why, in words fit for the operator."""


class LastAdminError(RoleError):
    """The change would leave the server without an active admin."""


def find_user(session: Session, address: str) -> User | None:
    """The account for a primary address or an alias, or ``None``."""
    return user_by_address(session, address.strip())


def list_admins(session: Session) -> list[User]:
    return list(session.scalars(select(User).where(User.is_admin.is_(True)).order_by(User.id)))


def eligible_for_grant(session: Session) -> list[User]:
    """The accounts the web may make admin: active, a User mailbox (not a Room), two-step on, not
    admin already. The picker lists these and nothing else."""
    return list(
        session.scalars(
            select(User)
            .join(Mailbox, Mailbox.owner_user_id == User.id)
            .join(WebTotp, WebTotp.user_id == User.id)
            .where(
                User.is_active.is_(True),
                User.is_admin.is_(False),
                Mailbox.mailbox_type == "User",
            )
            .order_by(func.lower(User.primary_address))
        )
    )


def active_admin_count(session: Session) -> int:
    return (
        session.scalar(
            select(func.count())
            .select_from(User)
            .where(User.is_admin.is_(True), User.is_active.is_(True))
        )
        or 0
    )


def _is_user_mailbox(user: User) -> bool:
    return user.mailbox is not None and user.mailbox.mailbox_type == "User"


def has_two_step(session: Session, user: User) -> bool:
    return session.get(WebTotp, user.id) is not None


def guard_last_admin(session: Session, user: User, what: str = "revoked") -> None:
    """Raise :class:`LastAdminError` when ``user`` is the last active admin.

    Call it before revoking, disabling or deleting an account. An account that is not an active
    admin never trips it.
    """
    if user.is_admin and user.is_active and active_admin_count(session) <= 1:
        raise LastAdminError(
            f"{user.primary_address} is the last active admin and cannot be {what}; "
            "make another account admin first"
        )


def grant_admin(session: Session, user: User, *, strict: bool = True, actor: Actor = CLI) -> bool:
    """Make ``user`` an admin. ``True`` when it changed, ``False`` when already admin."""
    if strict:
        if not user.is_active:
            raise RoleError(f"{user.primary_address} is disabled")
        if not _is_user_mailbox(user):
            raise RoleError(f"{user.primary_address} is not a user mailbox")
        if not has_two_step(session, user):
            raise RoleError(
                f"{user.primary_address} has no two-step sign-in; it must set it up first"
            )
    if user.is_admin:
        return False
    user.is_admin = True
    session.flush()
    audit.record(
        session,
        action="admin-grant",
        actor=actor.address,
        actor_id=actor.id,
        ip=actor.ip,
        target=user.primary_address,
        detail={"strict": strict},
    )
    notices.role_changed(
        session, granted=True, target=user, actor_address=actor.address, ip=actor.ip
    )
    return True


def revoke_admin(session: Session, user: User, *, actor: Actor = CLI) -> bool:
    """Take the role away. ``True`` when it changed; refused for the last active admin."""
    if not user.is_admin:
        return False
    guard_last_admin(session, user)
    user.is_admin = False
    # The elevation ends with the role (the web gate also re-reads the flag on every request, so
    # this is the second lock: a later re-grant starts from a fresh password and code).
    session.execute(
        update(WebSession)
        .where(WebSession.user_id == user.id)
        .values(admin_until=None, admin_absolute_until=None, sudo_until=None)
    )
    session.flush()
    audit.record(
        session,
        action="admin-revoke",
        actor=actor.address,
        actor_id=actor.id,
        ip=actor.ip,
        target=user.primary_address,
    )
    notices.role_changed(
        session, granted=False, target=user, actor_address=actor.address, ip=actor.ip
    )
    return True


def transfer_admin(session: Session, source: User, target: User, *, actor: Actor = CLI) -> None:
    """Grant ``target`` (strictly) and revoke ``source``, together."""
    if source.id == target.id:
        raise RoleError("the transfer is to the same account")
    if not source.is_admin:
        raise RoleError(f"{source.primary_address} is not an admin")
    grant_admin(session, target, strict=True, actor=actor)
    revoke_admin(session, source, actor=actor)


def promote_first_user(
    session: Session, user: User, *, no_login: bool = False, actor: Actor = CLI
) -> bool:
    """Make ``user`` admin when it is the only account there is.

    For a freshly created account (flushed) that can sign in: a ``--no-login`` or Room mailbox is
    never promoted, and neither is any account once another one exists.
    """
    if no_login or not _is_user_mailbox(user):
        return False
    others = session.scalar(select(func.count()).select_from(User).where(User.id != user.id))
    if others:
        return False
    if not user.is_admin:
        user.is_admin = True
        session.flush()
        audit.record(
            session,
            action="admin-first-user",
            actor=actor.address,
            actor_id=actor.id,
            ip=actor.ip,
            target=user.primary_address,
        )
    return True
