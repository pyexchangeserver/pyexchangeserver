"""The Users panel's store functions (each runs inside ONE ``DbWork`` call). They take ids and
plain values and answer plain values: a refusal is an :class:`Outcome`, never an exception, and
the transaction it ran in has changed nothing.

WRITE TABLE (README, "What each app package has"). Accounts are server administration, not mailbox
data: EWS and EAS have no counterpart, so there is no parity test; each write is the one
``adminops`` call named here (which writes its audit row in the same transaction), pinned by
``tests/web/admin``.

============== ============================================= ==============================
function       stored                                        written by
============== ============================================= ==============================
create         the user, its mailbox and primary address     ``accounts.create_account``
edit_names     display, given and family name                ``accounts.edit_names``
reset_password ``User.password_hash``                        ``accounts.reset_password``
set_active     ``User.is_active``                            ``accounts.enable_user`` /
                                                             ``accounts.disable_user``
alias_add      an address row for the user                   ``aliases.add``
alias_remove   that address row removed                      ``aliases.remove``
============== ============================================= ==============================

``delete_refusal`` only checks (the deletion itself runs in ``adminops.accounts``).
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy.orm import Session

from ....adminops import accounts, aliases, notices
from ....adminops.accounts import AccountError
from ....adminops.audit import Actor
from ....adminops.roles import RoleError
from ....store import User


@dataclass(frozen=True)
class Outcome:
    ok: bool
    message: str = ""
    user_id: int = 0
    #: For an alias added: the account's primary address (the MX check needs it).
    owner: str = ""
    #: For an alias refused because its domain has no row: that domain.
    domain: str = ""


REFUSALS = (AccountError, RoleError)


def create(
    session: Session,
    *,
    actor: Actor,
    address: str,
    kind: str,
    password: str,
    display_name: str,
    given_name: str,
    surname: str,
) -> Outcome:
    try:
        user = accounts.create_account(
            session,
            address=address,
            kind=kind,
            password=password,
            display_name=display_name,
            given_name=given_name,
            surname=surname,
            actor=actor,
        )
    except REFUSALS as error:
        session.rollback()
        return Outcome(False, str(error))
    notices.account_created(session, user, actor_address=actor.address, ip=actor.ip)
    return Outcome(True, user_id=user.id)


def edit_names(
    session: Session,
    user_id: int,
    *,
    actor: Actor,
    display_name: str,
    given_name: str,
    surname: str,
) -> Outcome:
    user = session.get(User, user_id)
    if user is None:
        return Outcome(False, "That account does not exist.")
    try:
        accounts.edit_names(
            session,
            user,
            display_name=display_name,
            given_name=given_name,
            surname=surname,
            actor=actor,
        )
    except REFUSALS as error:
        session.rollback()
        return Outcome(False, str(error))
    return Outcome(True, user_id=user_id)


def _user(session: Session, user_id: int) -> User | None:
    return session.get(User, user_id)


def reset_password(session: Session, user_id: int, *, actor: Actor, new_hash: str) -> Outcome:
    user = _user(session, user_id)
    if user is None:
        return Outcome(False, "That account does not exist.")
    try:
        accounts.reset_password(session, user, new_hash, actor=actor)
    except REFUSALS as error:
        session.rollback()
        return Outcome(False, str(error))
    return Outcome(True, user_id=user_id)


def set_active(session: Session, user_id: int, *, actor: Actor, active: bool) -> Outcome:
    user = _user(session, user_id)
    if user is None:
        return Outcome(False, "That account does not exist.")
    try:
        if active:
            accounts.enable_user(session, user, actor=actor)
        else:
            accounts.disable_user(session, user, actor=actor)
    except REFUSALS as error:
        session.rollback()
        return Outcome(False, str(error))
    return Outcome(True, user_id=user_id)


def delete_refusal(
    session: Session, user_id: int, confirm_address: str, actor: Actor
) -> str | None:
    """The sentence that says why a delete is refused now, or ``None`` when it may start (the
    delete itself runs as a job: :func:`adminops.jobs.delete_user_work`)."""
    try:
        accounts.check_deletable(session, user_id, confirm_address, actor)
    except REFUSALS as error:
        return str(error)
    return None


def alias_add(session: Session, user_id: int, address: str, *, actor: Actor) -> Outcome:
    """On success ``message`` is the stored alias and ``owner`` the account's address."""
    user = _user(session, user_id)
    if user is None:
        return Outcome(False, "That account does not exist.")
    try:
        stored = aliases.add(session, user, address, actor=actor, create_domain=False)
    except aliases.MissingDomainError as error:
        session.rollback()
        return Outcome(False, str(error), domain=error.domain)
    except REFUSALS as error:
        session.rollback()
        return Outcome(False, str(error))
    notices.alias_changed(
        session, user, stored, added=True, actor_address=actor.address, ip=actor.ip
    )
    return Outcome(True, stored, user_id, owner=user.primary_address)


def alias_remove(session: Session, user_id: int, address: str, *, actor: Actor) -> Outcome:
    user = _user(session, user_id)
    if user is None:
        return Outcome(False, "That account does not exist.")
    try:
        removed = aliases.remove(session, address, owner=user, actor=actor)
    except REFUSALS as error:
        session.rollback()
        return Outcome(False, str(error))
    notices.alias_changed(
        session, user, removed, added=False, actor_address=actor.address, ip=actor.ip
    )
    return Outcome(True, user_id=user_id)
