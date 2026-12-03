"""The Admins panel's store functions (one ``DbWork`` call each); a refusal is an ``Outcome``.

WRITE TABLE (README, "What each app package has"). These are server administration, not mailbox
data: EWS and EAS have no counterpart, so there is no parity test; each write is the one
``adminops.roles`` call named here, which writes its own audit row in the same transaction, and
``tests/web/admin`` pins them.

=========== ========================================== ===========================
function    stored column                              written by
=========== ========================================== ===========================
grant       ``User.is_admin`` set                      ``roles.grant_admin``
revoke      ``User.is_admin`` cleared                  ``roles.revoke_admin``
transfer    ``User.is_admin`` moved from actor to one  ``roles.transfer_admin``
=========== ========================================== ===========================

``roster`` only reads.
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy.orm import Session

from ....adminops import roles
from ....adminops.audit import Actor
from ....store import User


@dataclass(frozen=True)
class AdminRow:
    id: int
    address: str
    display_name: str
    is_active: bool
    two_step: bool


@dataclass(frozen=True)
class Candidate:
    id: int
    address: str
    display_name: str


@dataclass(frozen=True)
class Roster:
    admins: tuple[AdminRow, ...]
    candidates: tuple[Candidate, ...]


@dataclass(frozen=True)
class Outcome:
    ok: bool
    message: str = ""


def roster(session: Session) -> Roster:
    return Roster(
        admins=tuple(
            AdminRow(
                u.id, u.primary_address, u.display_name, u.is_active, roles.has_two_step(session, u)
            )
            for u in roles.list_admins(session)
        ),
        candidates=tuple(
            Candidate(u.id, u.primary_address, u.display_name)
            for u in roles.eligible_for_grant(session)
        ),
    )


def _target(session: Session, raw: str) -> User | None:
    """The account a picker value names: a plain account id, nothing else."""
    if not raw.isascii() or not raw.isdigit() or len(raw) > 12:
        return None
    return session.get(User, int(raw))


def grant(session: Session, raw_id: str, *, actor: Actor) -> Outcome:
    target = _target(session, raw_id)
    if target is None:
        return Outcome(False, "Pick an account from the list.")
    try:
        roles.grant_admin(session, target, strict=True, actor=actor)
    except roles.RoleError as error:
        session.rollback()
        return Outcome(False, str(error))
    return Outcome(True)


def revoke(session: Session, raw_id: str, *, actor: Actor) -> Outcome:
    target = _target(session, raw_id)
    if target is None or not target.is_admin:
        return Outcome(False, "That account is not an admin.")
    try:
        roles.revoke_admin(session, target, actor=actor)
    except roles.RoleError as error:
        session.rollback()
        return Outcome(False, str(error))
    return Outcome(True)


def transfer(session: Session, raw_id: str, *, actor: Actor) -> Outcome:
    """Hand the acting admin's role to the picked account (never someone else's role)."""
    target = _target(session, raw_id)
    source = session.get(User, actor.id) if actor.id is not None else None
    if target is None or source is None:
        return Outcome(False, "Pick an account from the list.")
    try:
        roles.transfer_admin(session, source, target, actor=actor)
    except roles.RoleError as error:
        session.rollback()
        return Outcome(False, str(error))
    return Outcome(True)
