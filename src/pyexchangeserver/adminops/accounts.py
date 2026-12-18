"""Accounts, as the admin panel and the command line manage them.

Everything here is a plain function over a ``Session`` (or, for the long delete, the session
factory), shared by the web and the CLI so they cannot diverge. Each state change writes ONE audit
row in the caller's transaction. A refusal is an :class:`AccountError` whose message is written for
the operator; nothing has been changed when it is raised. Mail content is never read: the counts
here are rows and byte sizes.

**Deleting.** :func:`delete_user` removes an account that has been disabled first, only when the
address is typed exactly, never for the last active admin and never for oneself. Like
``admin.empty_mailbox`` it works in short transactions (``batch_size`` items each) so the live
server's writes wait a fraction of a second; the blob store's triggers drop each row's reference,
so ``check-blobs`` is clean afterwards and the bytes are reclaimed by the usual garbage pass. The
user row goes last, in the same transaction as its audit row, so a stopped delete is simply run
again. It is synchronous here: a mailbox of hundreds of thousands of items takes minutes (about
100 items per transaction), so the web runs it as a background job with progress
(:func:`adminops.jobs.delete_user_work`); this function stays the logic of both.
"""

from __future__ import annotations

import secrets
import unicodedata
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime

from sqlalchemy import ColumnElement, delete, func, or_, select, update
from sqlalchemy.orm import Session, sessionmaker

from ..store import (
    Attachment,
    DelegateGrant,
    Device,
    Folder,
    FolderPermission,
    InboxRule,
    Item,
    ItemProperty,
    ItemTombstone,
    Mailbox,
    OofSettings,
    OutboundMessage,
    OutboundState,
    Recipient,
    SyncClientAdd,
    SyncState,
    User,
    UserAddress,
    WebPending,
    WebSession,
    app_passwords,
    create_user,
    session_scope,
)
from ..store.models import (
    FolderTombstone,
    MailDomain,
    NotificationSubscription,
    OofReplyLog,
    SyncHeld,
    TrustedForwarder,
    WebPref,
    WebTotp,
)
from ..store.provisioning import normalize_alias_address
from . import audit, notices, passwords, roles
from .audit import CLI, Actor
from .domains import address_domain

DEFAULT_BATCH_SIZE = 100
#: The kinds a new account can be: a person, a bookable room, or a mailbox nobody signs in to.
KIND_USER = "User"
KIND_ROOM = "Room"
KIND_NO_LOGIN = "NoLogin"
KINDS = (KIND_USER, KIND_ROOM, KIND_NO_LOGIN)
NAME_LIMITS = {"display_name": 256, "given_name": 128, "surname": 128}
PAGE_SIZE = 50
_UNSENT = (OutboundState.QUEUED, OutboundState.COMPOSING, OutboundState.SCHEDULED)


class AccountError(Exception):
    """A change that is refused; the message says why, in words fit for the operator."""


# ---------------------------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------------------------

_KIND_PREFIXES: tuple[tuple[str, str], ...] = (
    ("IPM.Appointment", "calendar"),
    ("IPM.Schedule", "mail"),
    ("IPM.Contact", "contacts"),
    ("IPM.DistList", "contacts"),
    ("IPM.Task", "tasks"),
    ("IPM.StickyNote", "notes"),
    ("IPM.Note", "mail"),
)


def _kind_of(message_class: str, associated: bool) -> str:
    if associated:
        return "other"
    for prefix, kind in _KIND_PREFIXES:
        if message_class.startswith(prefix):
            return kind
    return "other"


@dataclass(frozen=True)
class UserRow:
    """One line of the list. Counts and sizes only; nothing from an item."""

    id: int
    address: str
    display_name: str
    mailbox_type: str
    is_active: bool
    is_admin: bool
    aliases: int
    items: int
    size: int


@dataclass(frozen=True)
class UserDetail:
    row: UserRow
    given_name: str
    surname: str
    created_at: datetime
    alias_addresses: tuple[str, ...]
    #: items per kind: mail, calendar, contacts, tasks, notes, other
    by_kind: dict[str, int]
    devices: int
    web_sessions: int
    delegates_of_them: int
    delegates_for_others: int
    rules: int
    unsent: int
    two_step: bool


def list_users(
    session: Session,
    *,
    query: str = "",
    state: str = "all",
    kind: str = "all",
    limit: int = PAGE_SIZE,
    offset: int = 0,
) -> tuple[list[UserRow], int]:
    """The accounts matching the filters (page ``offset``/``limit``) and how many match in all.

    ``query`` matches part of the address, an alias or the display name (case-folded; ``%`` and
    ``_`` are ordinary characters). ``state`` is ``all``, ``active``, ``disabled`` or ``admin``;
    ``kind`` is ``all``, ``User`` or ``Room``.
    """
    base = select(User.id).join(Mailbox, Mailbox.owner_user_id == User.id, isouter=True)
    query = query.strip()[:200]
    if query:
        alias_ids = select(UserAddress.user_id).where(
            UserAddress.address.icontains(query, autoescape=True)
        )
        base = base.where(
            or_(
                User.primary_address.icontains(query, autoescape=True),
                User.display_name.icontains(query, autoescape=True),
                User.id.in_(alias_ids),
            )
        )
    if state == "active":
        base = base.where(User.is_active.is_(True))
    elif state == "disabled":
        base = base.where(User.is_active.is_(False))
    elif state == "admin":
        base = base.where(User.is_admin.is_(True))
    if kind in (KIND_USER, KIND_ROOM):
        base = base.where(Mailbox.mailbox_type == kind)
    total = session.scalar(select(func.count()).select_from(base.subquery())) or 0
    ids = list(
        session.scalars(
            base.order_by(func.lower(User.primary_address), User.id).limit(limit).offset(offset)
        )
    )
    return _rows(session, ids), total


def _rows(session: Session, ids: list[int]) -> list[UserRow]:
    if not ids:
        return []
    users = {u.id: u for u in session.scalars(select(User).where(User.id.in_(ids)))}
    boxes = {
        owner: (mailbox_id, kind)
        for owner, mailbox_id, kind in session.execute(
            select(Mailbox.owner_user_id, Mailbox.id, Mailbox.mailbox_type).where(
                Mailbox.owner_user_id.in_(ids)
            )
        )
    }
    totals = {
        mailbox_id: (count, size or 0)
        for mailbox_id, count, size in session.execute(
            select(Item.mailbox_id, func.count(), func.sum(Item.size))
            .where(Item.mailbox_id.in_([m for m, _ in boxes.values()]))
            .group_by(Item.mailbox_id)
        )
    }
    alias_counts = session.execute(
        select(UserAddress.user_id, func.count())
        .where(UserAddress.user_id.in_(ids))
        .group_by(UserAddress.user_id)
    ).all()
    aliases = {row[0]: row[1] for row in alias_counts}
    out = []
    for uid in ids:
        user = users[uid]
        mailbox_id, kind = boxes.get(uid, (0, KIND_USER))
        count, size = totals.get(mailbox_id, (0, 0))
        out.append(
            UserRow(
                id=uid,
                address=user.primary_address,
                display_name=user.display_name,
                mailbox_type=kind,
                is_active=user.is_active,
                is_admin=user.is_admin,
                aliases=aliases.get(uid, 0),
                items=count,
                size=size,
            )
        )
    return out


def user_detail(session: Session, user_id: int) -> UserDetail | None:
    user = session.get(User, user_id)
    if user is None:
        return None
    (row,) = _rows(session, [user_id])
    mailbox_id = user.mailbox.id if user.mailbox else 0
    by_kind: Counter[str] = Counter()
    for message_class, associated, count in session.execute(
        select(Item.message_class, Item.is_associated, func.count())
        .where(Item.mailbox_id == mailbox_id)
        .group_by(Item.message_class, Item.is_associated)
    ):
        by_kind[_kind_of(message_class, associated)] += count

    def count_of(model: type, *where: ColumnElement[bool]) -> int:
        return session.scalar(select(func.count()).select_from(model).where(*where)) or 0

    return UserDetail(
        row=row,
        given_name=user.given_name,
        surname=user.surname,
        created_at=user.created_at,
        alias_addresses=tuple(
            session.scalars(
                select(UserAddress.address)
                .where(UserAddress.user_id == user_id)
                .order_by(UserAddress.address)
            )
        ),
        by_kind=dict(by_kind),
        devices=count_of(Device, Device.user_id == user_id),
        web_sessions=count_of(WebSession, WebSession.user_id == user_id),
        delegates_of_them=count_of(DelegateGrant, DelegateGrant.grantor_mailbox_id == mailbox_id),
        delegates_for_others=count_of(DelegateGrant, DelegateGrant.grantee_user_id == user_id),
        rules=count_of(InboxRule, InboxRule.mailbox_id == mailbox_id),
        unsent=count_of(
            OutboundMessage,
            OutboundMessage.mailbox_id == mailbox_id,
            OutboundMessage.state.in_(_UNSENT),
        ),
        two_step=session.get(WebTotp, user_id) is not None,
    )


# ---------------------------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------------------------


def clean_name(value: str, field_name: str) -> str:
    """A name as typed: trimmed, at most its column's length, no control characters. Markup is
    allowed (it is stored as text and always shown escaped)."""
    text = value.strip()
    if any(unicodedata.category(ch).startswith("C") for ch in text):
        raise AccountError("A name cannot hold control characters.")
    limit = NAME_LIMITS[field_name]
    if len(text) > limit:
        raise AccountError(f"A name can be at most {limit} characters.")
    return text


def new_address(session: Session, address: str) -> str:
    """The stored form of a new account address: plain ``local@domain``, lower case, in a domain
    this server handles (a ``mail_domain`` row), and not taken by any account or alias."""
    try:
        cleaned = normalize_alias_address(address)
    except ValueError:
        raise AccountError(
            "That is not a plain email address (letters, digits and . _ - + only, like "
            "name@example.com)."
        ) from None
    domain = address_domain(cleaned)
    known = session.scalar(select(MailDomain.id).where(MailDomain.name == domain))
    if known is None:
        raise AccountError(
            f"{domain} is not one of this server's mail domains. Add the domain first, "
            "then create the account."
        )
    taken = session.scalar(
        select(User).where(func.lower(User.primary_address) == cleaned)
    ) or session.scalar(select(UserAddress).where(func.lower(UserAddress.address) == cleaned))
    if taken is not None:
        raise AccountError(f"{cleaned} is already in use on this server.")
    return cleaned


def check_password(password: str, address: str) -> None:
    """Raise :class:`AccountError` with the policy's sentences when ``password`` is refused."""
    found = passwords.problems(password, address)
    if found:
        raise AccountError(" ".join(found))


# ---------------------------------------------------------------------------------------------
# Creating and editing
# ---------------------------------------------------------------------------------------------


def create_account(
    session: Session,
    *,
    address: str,
    kind: str,
    password: str = "",
    display_name: str = "",
    given_name: str = "",
    surname: str = "",
    actor: Actor = CLI,
) -> User:
    """Make a User, a Room or a no-login mailbox.

    A User needs a password the policy accepts. A Room and a no-login mailbox get a random one
    that is used once to make the hash and never kept (a Room is booked, not signed in to). The
    first account of an empty server that can sign in becomes the admin.
    """
    if kind not in KINDS:
        raise AccountError("Choose what kind of mailbox to make.")
    stored = new_address(session, address)
    names = {
        "display_name": clean_name(display_name, "display_name"),
        "given_name": clean_name(given_name, "given_name"),
        "surname": clean_name(surname, "surname"),
    }
    if kind == KIND_USER:
        check_password(password, stored)
    else:
        password = secrets.token_urlsafe(48)
    first = session.scalar(select(func.count()).select_from(User)) == 0
    user = create_user(
        session,
        stored,
        password,
        mailbox_type=KIND_ROOM if kind == KIND_ROOM else KIND_USER,
        **names,
    )
    session.flush()
    audit.record(
        session,
        action="user-create",
        actor=actor.address,
        actor_id=actor.id,
        ip=actor.ip,
        target=stored,
        detail={"kind": kind, "first_account": first},
    )
    roles.promote_first_user(session, user, no_login=kind != KIND_USER, actor=actor)
    return user


def edit_names(
    session: Session,
    user: User,
    *,
    display_name: str,
    given_name: str,
    surname: str,
    actor: Actor = CLI,
) -> None:
    """Change the three names. The address, the password and the mailbox are not touched."""
    shown = clean_name(display_name, "display_name") or user.primary_address
    given = clean_name(given_name, "given_name")
    family = clean_name(surname, "surname")
    if (shown, given, family) == (user.display_name, user.given_name, user.surname):
        return
    user.display_name, user.given_name, user.surname = shown, given, family
    session.flush()
    audit.record(
        session,
        action="user-edit-names",
        actor=actor.address,
        actor_id=actor.id,
        ip=actor.ip,
        target=user.primary_address,
        detail={"display_name": shown},
    )


# ---------------------------------------------------------------------------------------------
# Password, disable, enable
# ---------------------------------------------------------------------------------------------


def end_web_sessions(session: Session, user_id: int) -> int:
    """Delete the account's web sessions and pending sign-ins; the number of sessions ended."""
    ended = session.execute(delete(WebSession).where(WebSession.user_id == user_id))
    session.execute(delete(WebPending).where(WebPending.user_id == user_id))
    return getattr(ended, "rowcount", 0) or 0


def _not_self(user: User, actor: Actor, what: str) -> None:
    if actor.id is not None and actor.id == user.id:
        raise AccountError(
            f"You cannot {what} your own account here. Ask another admin, so that you cannot lock "
            "yourself out by mistake."
        )


def reset_password(session: Session, user: User, new_hash: str, *, actor: Actor = CLI) -> int:
    """Set a new password (already hashed by the caller: argon2 does not belong inside a write
    transaction), end the account's web sessions, tell the user in their Inbox who did it.
    Returns the number of web sessions ended. The password itself is never recorded."""
    _not_self(user, actor, "reset the password of")
    app_passwords.replace_password(session, user, new_hash)
    session.flush()
    ended = end_web_sessions(session, user.id)
    audit.record(
        session,
        action="user-password-reset",
        actor=actor.address,
        actor_id=actor.id,
        ip=actor.ip,
        target=user.primary_address,
        detail={"web_sessions_ended": ended},
    )
    notices.password_reset(session, user, actor_address=actor.address, ip=actor.ip)
    return ended


def disable_user(session: Session, user: User, *, actor: Actor = CLI) -> bool:
    """Stop the account signing in anywhere. Mail still arrives. ``False`` if already disabled."""
    _not_self(user, actor, "disable")
    if not user.is_active:
        return False
    roles.guard_last_admin(session, user, "disabled")
    user.is_active = False
    session.flush()
    ended = end_web_sessions(session, user.id)
    audit.record(
        session,
        action="user-disable",
        actor=actor.address,
        actor_id=actor.id,
        ip=actor.ip,
        target=user.primary_address,
        detail={"web_sessions_ended": ended},
    )
    return True


def enable_user(session: Session, user: User, *, actor: Actor = CLI) -> bool:
    """Let a disabled account sign in again. ``False`` if it was not disabled."""
    if user.is_active:
        return False
    user.is_active = True
    session.flush()
    audit.record(
        session,
        action="user-enable",
        actor=actor.address,
        actor_id=actor.id,
        ip=actor.ip,
        target=user.primary_address,
    )
    return True


# ---------------------------------------------------------------------------------------------
# Deleting
# ---------------------------------------------------------------------------------------------


@dataclass
class DeleteResult:
    """What a delete removed (counts only), for the page and the audit row."""

    address: str = ""
    items: int = 0
    folders: int = 0
    devices: int = 0
    delegates: int = 0
    rules: int = 0
    web_sessions: int = 0
    queue_rows: int = 0
    unsent: int = 0
    aliases: int = 0

    def detail(self) -> dict[str, int]:
        return {k: v for k, v in self.__dict__.items() if isinstance(v, int)}

    def sentences(self) -> list[str]:
        parts = [
            f"{self.items} item(s) and {self.folders} folder(s) of the mailbox",
            f"{self.devices} device(s)",
            f"{self.delegates} delegate grant(s)",
            f"{self.rules} inbox rule(s)",
            f"{self.web_sessions} web session(s)",
            f"{self.aliases} alias address(es)",
            f"{self.queue_rows} row(s) of the send queue, {self.unsent} of them never sent",
        ]
        return parts


@dataclass
class _Plan:
    user_id: int
    address: str
    mailbox_id: int | None
    item_ids: list[int] = field(default_factory=list)
    device_ids: list[int] = field(default_factory=list)


def check_deletable(
    session: Session, user_id: int, confirm_address: str, actor: Actor = CLI
) -> User:
    """The account when a delete is allowed now (disabled, address typed exactly, not oneself, not
    the last admin); an :class:`AccountError` or :class:`roles.RoleError` otherwise. Reads no item,
    so a caller can answer a refusal at once and leave the long part to a job."""
    user = session.get(User, user_id)
    if user is None:
        raise AccountError("That account does not exist (it may already be deleted).")
    _not_self(user, actor, "delete")
    if user.is_active:
        raise AccountError("Disable the account first. A delete only follows a disable.")
    if confirm_address != user.primary_address:
        raise AccountError("The address you typed is not the account's address, letter for letter.")
    if user.is_admin:
        others = session.scalar(
            select(func.count())
            .select_from(User)
            .where(User.is_admin.is_(True), User.is_active.is_(True), User.id != user.id)
        )
        if not others:
            raise roles.LastAdminError(
                f"{user.primary_address} is an admin and no other active admin exists; "
                "make another account admin first"
            )
    return user


def _plan_delete(session: Session, user_id: int, confirm_address: str, actor: Actor) -> _Plan:
    user = check_deletable(session, user_id, confirm_address, actor)
    mailbox = user.mailbox
    plan = _Plan(user_id, user.primary_address, mailbox.id if mailbox else None)
    plan.device_ids = list(session.scalars(select(Device.id).where(Device.user_id == user_id)))
    if mailbox is not None:
        # The relay marks nothing on a row it is sending (adminops/queue.py): a queued row that is
        # DUE (no next attempt, or one that has come) is the relay's, sent now or within seconds.
        # (The old test for state SENDING could never be true: no code sets that state.)
        moment = datetime.now(UTC)
        sending = session.scalar(
            select(func.count())
            .select_from(OutboundMessage)
            .where(
                OutboundMessage.mailbox_id == mailbox.id,
                OutboundMessage.state == OutboundState.QUEUED,
                or_(
                    OutboundMessage.next_attempt_at.is_(None),
                    OutboundMessage.next_attempt_at <= moment,
                ),
            )
        )
        if sending:
            raise AccountError(
                "A message from this account is being sent right now. Try again in a minute."
            )
        plan.item_ids = list(
            session.scalars(select(Item.id).where(Item.mailbox_id == mailbox.id).order_by(Item.id))
        )
    return plan


def delete_user(
    factory: sessionmaker[Session],
    user_id: int,
    *,
    confirm_address: str,
    actor: Actor = CLI,
    batch_size: int = DEFAULT_BATCH_SIZE,
    progress: Callable[[str], None] | None = None,
) -> DeleteResult:
    """Delete a disabled account and everything of it, in short transactions (see the module).

    Mail already delivered to it is gone with it; mail still arriving for its address is refused
    from then on (the address is free). Nothing is sent: no notice, receipt or cancellation.
    """
    say = progress or (lambda _m: None)
    with session_scope(factory) as session:
        plan = _plan_delete(session, user_id, confirm_address, actor)
    result = DeleteResult(address=plan.address)
    mailbox_id = plan.mailbox_id

    ids = plan.item_ids
    for start in range(0, len(ids), batch_size):
        batch = ids[start : start + batch_size]
        with session_scope(factory) as session:
            live = list(
                session.scalars(
                    select(Item.id).where(Item.id.in_(batch), Item.mailbox_id == mailbox_id)
                )
            )
            for model in (ItemProperty, Recipient, Attachment):
                session.execute(delete(model).where(model.item_id.in_(live)))
            session.execute(delete(Item).where(Item.id.in_(live)))
            result.items += len(live)
        say(f"  removed {result.items}/{len(ids)} items")

    with session_scope(factory) as session:
        user = session.get(User, user_id)
        if user is None:
            raise AccountError("That account was deleted meanwhile.")
        if user.is_active:
            raise AccountError(
                "The account was enabled again while it was being deleted. The mail already "
                f"removed ({result.items} item(s)) cannot be brought back; disable it and delete "
                "again to finish."
            )
        if mailbox_id is not None:
            _remove_late_items(session, mailbox_id, result)
        _remove_rest(session, user, mailbox_id, plan.device_ids, result)
        audit.record(
            session,
            action="user-delete",
            actor=actor.address,
            actor_id=actor.id,
            ip=actor.ip,
            target=plan.address,
            detail=result.detail(),
        )
    return result


def _remove_late_items(session: Session, mailbox_id: int, result: DeleteResult) -> None:
    """Mail delivered after the batches (a disabled account still receives) goes in the final
    transaction, the one that holds the write lock: it is a handful of rows, and nothing can arrive
    between this and the removal of the folders."""
    late = select(Item.id).where(Item.mailbox_id == mailbox_id)
    for model in (ItemProperty, Recipient, Attachment):
        session.execute(delete(model).where(model.item_id.in_(late)))
    result.items += _count(session.execute(delete(Item).where(Item.mailbox_id == mailbox_id)))


def _count(res: object) -> int:
    return getattr(res, "rowcount", 0) or 0


def _remove_rest(
    session: Session,
    user: User,
    mailbox_id: int | None,
    device_ids: list[int],
    result: DeleteResult,
) -> None:
    """The part of a delete that is small: folders, devices, grants, rules, queue, rows of the
    account. Children before parents (foreign keys are on)."""
    uid = user.id
    names = [user.primary_address.lower()]
    names += [
        a.lower()
        for a in session.scalars(select(UserAddress.address).where(UserAddress.user_id == uid))
    ]
    # What other mailboxes hold that names this account: its folder permissions there.
    session.execute(delete(FolderPermission).where(func.lower(FolderPermission.grantee).in_(names)))
    if device_ids:
        held = select(SyncState.id).where(SyncState.device_id.in_(device_ids))
        session.execute(delete(SyncHeld).where(SyncHeld.sync_state_id.in_(held)))
        session.execute(delete(SyncState).where(SyncState.device_id.in_(device_ids)))
        session.execute(delete(SyncClientAdd).where(SyncClientAdd.device_id.in_(device_ids)))
        # A send this device made for someone else's mailbox keeps its dedupe record, unlinked.
        session.execute(
            update(OutboundMessage)
            .where(OutboundMessage.device_id.in_(device_ids))
            .values(device_id=None)
        )
    if mailbox_id is not None:
        result.unsent = (
            session.scalar(
                select(func.count())
                .select_from(OutboundMessage)
                .where(OutboundMessage.mailbox_id == mailbox_id, OutboundMessage.state.in_(_UNSENT))
            )
            or 0
        )
        result.queue_rows = _count(
            session.execute(delete(OutboundMessage).where(OutboundMessage.mailbox_id == mailbox_id))
        )
        folder_ids = select(Folder.id).where(Folder.mailbox_id == mailbox_id)
        session.execute(delete(FolderPermission).where(FolderPermission.folder_id.in_(folder_ids)))
        for model in (ItemTombstone, FolderTombstone, NotificationSubscription):
            session.execute(delete(model).where(model.mailbox_id == mailbox_id))
        result.rules = _count(
            session.execute(delete(InboxRule).where(InboxRule.mailbox_id == mailbox_id))
        )
        result.delegates = _count(
            session.execute(
                delete(DelegateGrant).where(
                    or_(
                        DelegateGrant.grantor_mailbox_id == mailbox_id,
                        DelegateGrant.grantee_user_id == uid,
                    )
                )
            )
        )
        result.folders = _count(
            session.execute(delete(Folder).where(Folder.mailbox_id == mailbox_id))
        )
        session.execute(delete(Mailbox).where(Mailbox.id == mailbox_id))
    else:
        result.delegates = _count(
            session.execute(delete(DelegateGrant).where(DelegateGrant.grantee_user_id == uid))
        )
    result.devices = _count(session.execute(delete(Device).where(Device.user_id == uid)))
    result.web_sessions = _count(
        session.execute(delete(WebSession).where(WebSession.user_id == uid))
    )
    for model in (WebPending, WebPref, WebTotp, OofSettings, OofReplyLog, TrustedForwarder):
        session.execute(delete(model).where(model.user_id == uid))
    result.aliases = _count(session.execute(delete(UserAddress).where(UserAddress.user_id == uid)))
    session.execute(delete(User).where(User.id == uid))
    session.expire_all()
