"""Notices to the admins' own Inbox.

A notice is a short plain-text message from ``postmaster@<the recipient's domain>``, stored in the
recipient's Inbox through the normal delivery path (:func:`pyexchangeserver.delivery.deliver` with
``hooks=False``: no inbox rules, no auto-replies, so a forwarding rule cannot carry a security
notice out of the mailbox and nothing answers it). It is never queued for outbound: no byte leaves
the server.

Sent on: an elevation from an address not seen for the account in 30 days, an admin granted or
revoked. Later bundles add DKIM rotation and a domain added or removed with :func:`notify_admins`.
Delivery is best effort inside a savepoint: a notice that cannot be stored is logged and never
stops the action it reports (a revoked role must stay revoked).

The push to the phone is **NTFY_HOOK**, the one place it plugs in
(:mod:`pyexchangeserver.adminops.pushhook`: the server sets it when it starts, the command line for
the length of a command). It is called with every :class:`Notice` when the transaction that raised
it has committed; an exception in it is logged and ignored.
"""

from __future__ import annotations

import logging
import re
import unicodedata
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from email.message import EmailMessage
from email.utils import format_datetime, make_msgid

from sqlalchemy import event, select
from sqlalchemy.orm import Session, SessionTransaction

from ..content.headerguard import SMTP_POLICY
from ..delivery import deliver
from ..store.models import AdminAudit, User
from .audit import CLI_ACTOR

log = logging.getLogger(__name__)

#: An elevation from an address seen less recently than this is "new".
NEW_ADDRESS_AFTER = timedelta(days=30)
#: What the notice says of a user agent or other text from outside, at most.
_MAX_FIELD = 200
_CONTROL = re.compile(r"[\x00-\x1f\x7f  ]+")


@dataclass(frozen=True)
class Notice:
    """One notice, as the ntfy hook sees it (``kind`` is a short machine word)."""

    kind: str
    subject: str
    body: str
    #: For a kind whose push names who it is about (the sending rules): the account and a short
    #: fixed phrase for what happened. Other kinds leave them empty and push a fixed sentence.
    user: str = ""
    detail: str = ""


#: The plug for the push to the phone. ``None`` = no push.
NTFY_HOOK: Callable[[Notice], None] | None = None

#: The notices of a session's open transaction that are to be pushed, each with the (savepoint)
#: transaction it was raised in.
_TO_PUSH = "pyexchange.notices_to_push"


def _strip_format(text: str) -> str:
    """``text`` without its format characters (Unicode category Cf): the bidirectional overrides
    and isolates (U+202A-202E, U+2066-2069), the zero-width and joiner characters, the soft hyphen,
    the BOM. A rule name or a user agent is attacker-chosen text in a security notice; with these
    it could read as another line or another address."""
    if text.isascii():
        return text
    return "".join(ch for ch in text if unicodedata.category(ch) != "Cf")


def clean(value: object, limit: int = _MAX_FIELD) -> str:
    """Text from outside (a user agent, an address) made safe to put in a header or a line: control
    characters become spaces and the length is capped."""
    text = _CONTROL.sub(" ", _strip_format(str(value))).strip()
    return text if len(text) <= limit else text[: limit - 1] + "\N{HORIZONTAL ELLIPSIS}"


def _domain_of(address: str) -> str:
    return address.rsplit("@", 1)[-1] or "localhost"


def build_message(user: User, notice: Notice) -> bytes:
    """The wire form of the notice for ``user``'s Inbox."""
    message = EmailMessage(policy=SMTP_POLICY)
    domain = _domain_of(user.primary_address)
    message["From"] = f"Server notice <postmaster@{domain}>"
    message["To"] = user.primary_address
    message["Subject"] = clean(notice.subject, 150)
    message["Date"] = format_datetime(datetime.now(UTC))
    message["Message-ID"] = make_msgid(domain=domain)
    message["Auto-Submitted"] = "auto-generated"
    message["X-Pyexchange-Notice"] = clean(notice.kind, 40)
    message.set_content(notice.body)
    return message.as_bytes()


def deliver_notice(session: Session, user: User, notice: Notice) -> bool:
    """Store the notice in ``user``'s Inbox. ``False`` when the user has no mailbox or the delivery
    failed (logged); never raises."""
    mailbox = user.mailbox
    if mailbox is None:
        return False
    savepoint = session.begin_nested()
    try:
        deliver(session, mailbox, build_message(user, notice), hooks=False)
        savepoint.commit()
    except Exception:
        savepoint.rollback()
        log.exception("an admin notice could not be stored for %s", user.primary_address)
        return False
    return True


def _push(session: Session, notice: Notice) -> None:
    """Hand ``notice`` to the hook once its transaction has committed. The phone then hears of what
    has happened, not of a change that is rolled back, and no transaction waits for a push."""
    if NTFY_HOOK is None:
        return
    waiting: list[tuple[SessionTransaction | None, Notice]] | None = session.info.get(_TO_PUSH)
    if waiting is None:
        waiting = session.info[_TO_PUSH] = []
        event.listen(session, "after_commit", _after_commit)
        event.listen(session, "after_soft_rollback", _after_rollback)
        event.listen(session, "after_transaction_end", _after_the_end)
    waiting.append((session.get_nested_transaction() or session.get_transaction(), notice))


def _after_commit(session: Session) -> None:
    if session.in_nested_transaction():  # (a savepoint was released: the rest is still open)
        return
    waiting = session.info[_TO_PUSH]
    due = [notice for _raised_in, notice in waiting]
    waiting.clear()
    for notice in due:
        try:
            if NTFY_HOOK is not None:
                NTFY_HOOK(notice)
        except Exception:
            log.exception("the ntfy hook failed for the notice %r", notice.kind)


def _after_rollback(session: Session, taken_back: SessionTransaction) -> None:
    """Forget what was raised inside a savepoint that is rolled back."""

    def stands(raised_in: SessionTransaction | None) -> bool:
        while raised_in is not None and raised_in is not taken_back:
            raised_in = raised_in.parent
        return raised_in is None

    waiting = session.info[_TO_PUSH]
    waiting[:] = [entry for entry in waiting if stands(entry[0])]


def _after_the_end(session: Session, transaction: SessionTransaction) -> None:
    """The whole transaction is over: what it has not handed on by now was never committed."""
    if transaction.parent is None:
        session.info[_TO_PUSH].clear()


def send(session: Session, recipients: Sequence[User], notice: Notice) -> int:
    """Deliver ``notice`` to each of ``recipients`` (once each), and push it once the transaction
    has committed. Returns the number of Inboxes it reached."""
    reached = _store(session, recipients, notice)
    _push(session, notice)
    return reached


def _store(session: Session, recipients: Sequence[User], notice: Notice) -> int:
    """The Inbox half of :func:`send`, with no push."""
    seen: set[int] = set()
    reached = 0
    for user in recipients:
        if user.id in seen or not user.is_active:
            continue
        seen.add(user.id)
        reached += deliver_notice(session, user, notice)
    return reached


def active_admins(session: Session) -> list[User]:
    return list(
        session.scalars(
            select(User).where(User.is_admin.is_(True), User.is_active.is_(True)).order_by(User.id)
        )
    )


def notify_admins(session: Session, notice: Notice, *, also: Sequence[User] = ()) -> int:
    """Deliver ``notice`` to every active admin (and to ``also``)."""
    return send(session, [*active_admins(session), *also], notice)


# ---------------------------------------------------------------------------------------------
# The notices themselves
# ---------------------------------------------------------------------------------------------


def _when(at: datetime) -> str:
    return at.astimezone(UTC).strftime("%d %b %Y, %H:%M UTC")


def _by(actor_address: str) -> str:
    """Who did it. ``cli`` is the audit log's word for the command line; whoever reads a notice is
    told what that is."""
    if actor_address == CLI_ACTOR:
        return "with pyexchange-admin on the server (cli)"
    return f"by {clean(actor_address)}"


def address_seen_recently(
    session: Session, user_id: int, ip: str, now: datetime | None = None
) -> bool:
    """Whether the account was elevated from ``ip`` within the last 30 days (by the audit log)."""
    if not ip:
        return False
    now = now or datetime.now(UTC)
    found = session.scalar(
        select(AdminAudit.id)
        .where(
            AdminAudit.action == "admin-elevate",
            AdminAudit.actor_id == user_id,
            AdminAudit.ip == ip,
            AdminAudit.at > now - NEW_ADDRESS_AFTER,
        )
        .limit(1)
    )
    return found is not None


def elevation_from_new_address(
    session: Session, user: User, ip: str, agent: str, now: datetime | None = None
) -> bool:
    """Tell every admin about an elevation of ``user`` from an address not seen for them in 30
    days. Call it BEFORE the elevation's own audit row is written. Returns whether it notified."""
    now = now or datetime.now(UTC)
    if address_seen_recently(session, user.id, ip, now):
        return False
    where = clean(ip) or "an unknown address"
    notice = Notice(
        kind="elevation-new-address",
        subject=f"Admin opened from a new address: {clean(user.primary_address, 80)}",
        body=(
            f"{clean(user.primary_address)} opened the admin from {where} "
            f"at {_when(now)}.\n"
            f"Browser: {clean(agent) or 'unknown'}\n\n"
            "That address has not been used for this account in the last 30 days.\n"
            "If this was you, there is nothing to do. If it was not, change the account's "
            "password and turn two-step off and on again; the audit log has the details.\n"
        ),
    )
    notify_admins(session, notice)
    return True


def role_changed(
    session: Session, *, granted: bool, target: User, actor_address: str, ip: str = ""
) -> None:
    """Tell every admin that ``target`` was made an admin, or stopped being one. A revoked
    account is told too (it is no longer in the admin list)."""
    verb = "granted" if granted else "revoked"
    where = f" from {clean(ip)}" if ip else ""
    notice = Notice(
        kind=f"admin-{verb}",
        subject=f"Admin {verb}: {clean(target.primary_address, 80)}",
        body=(
            f"The admin role of {clean(target.primary_address)} was {verb} "
            f"{_by(actor_address)}{where} at {_when(datetime.now(UTC))}.\n\n"
            "If you did not expect this, check the audit log.\n"
        ),
    )
    notify_admins(session, notice, also=[] if granted else [target])


def password_reset(session: Session, user: User, *, actor_address: str, ip: str = "") -> None:
    """Tell ``user`` in their own Inbox that an admin reset their password, naming the admin.
    The new password is never in it. (Not sent to the admins: the audit log has the row.)"""
    where = f" (from {clean(ip)})" if ip else ""
    notice = Notice(
        kind="password-reset",
        subject="Your password was reset by an administrator",
        body=(
            f"The password of {clean(user.primary_address)} was reset "
            f"{_by(actor_address)}{where} at {_when(datetime.now(UTC))}.\n\n"
            "You were signed out of webmail and all app passwords were revoked. Ask the "
            "administrator for your new password. If you use two-step sign-in, open Settings "
            "in webmail and create a new app password for each device. Otherwise, update "
            "your devices with the new account password.\n\n"
            "If you did not expect this, tell another administrator.\n"
        ),
    )
    send(session, [user], notice)


def _domain_added(name: str) -> str:
    """The line about a domain the command line added on the way (the panel adds one by itself, with
    a notice of its own)."""
    return f"{clean(name)} was added to this server's mail domains with it.\n" if name else ""


def account_created(
    session: Session, user: User, *, actor_address: str, ip: str = "", new_domain: str = ""
) -> None:
    """Tell every admin that ``actor_address`` made the account ``user``, and its domain with it if
    that is ``new_domain``."""
    where = f" from {clean(ip)}" if ip else ""
    notice = Notice(
        kind="account-created",
        subject=f"Account created: {clean(user.primary_address, 80)}",
        body=(
            f"The account {clean(user.primary_address)} was created "
            f"{_by(actor_address)}{where} at {_when(datetime.now(UTC))}.\n"
            f"{_domain_added(new_domain)}\n"
            "If you did not expect this, check the audit log.\n"
        ),
    )
    notify_admins(session, notice)


def alias_changed(
    session: Session,
    owner: User,
    alias: str,
    *,
    added: bool,
    actor_address: str,
    ip: str = "",
    new_domain: str = "",
) -> None:
    """Tell every admin (and the account concerned) that an alias was added to or removed from
    ``owner``: mail for an alias goes to whoever holds it. ``new_domain`` is the alias's domain when
    it was added to the server with the alias."""
    verb = "added to" if added else "removed from"
    where = f" from {clean(ip)}" if ip else ""
    notice = Notice(
        kind="alias-added" if added else "alias-removed",
        subject=f"Alias {clean(alias, 60)} {verb} {clean(owner.primary_address, 60)}",
        body=(
            f"The alias {clean(alias)} was {verb} the account {clean(owner.primary_address)} "
            f"{_by(actor_address)}{where} at {_when(datetime.now(UTC))}.\n"
            f"{_domain_added(new_domain)}\n"
            "Mail sent to an alias is delivered to the account that holds it.\n"
            "If you did not expect this, check the audit log.\n"
        ),
    )
    notify_admins(session, notice, also=[owner])


def access_granted(
    session: Session, owner: User, what: str, *, actor_address: str, ip: str = ""
) -> None:
    """Tell ``owner`` in their own Inbox that an admin gave someone access to their mailbox,
    naming the admin. ``what`` is one plain sentence about the grant (never a message)."""
    where = f" (from {clean(ip)})" if ip else ""
    notice = Notice(
        kind="access-granted",
        subject="An administrator changed who can reach your mailbox",
        body=(
            f"{clean(actor_address)}{where} changed access to the mailbox "
            f"{clean(owner.primary_address)} at {_when(datetime.now(UTC))}: {clean(what)}\n\n"
            "If you did not expect this, tell another administrator.\n"
        ),
    )
    send(session, [owner], notice)


def admin_enrolled(session: Session, user: User, *, ip: str = "") -> None:
    """Tell every admin that the admin ``user`` set up two-step sign-in (with a one-time code)."""
    where = f" from {clean(ip)}" if ip else ""
    notice = Notice(
        kind="admin-enrolled",
        subject=f"Admin two-step set up: {clean(user.primary_address, 80)}",
        body=(
            f"{clean(user.primary_address)} set up two-step sign-in{where} at "
            f"{_when(datetime.now(UTC))}, using a one-time code.\n\n"
            "If this was not expected, take the admin role away (Admins) and check the audit "
            "log.\n"
        ),
    )
    notify_admins(session, notice)


def sending_rules_changed(
    session: Session,
    user: User,
    lines: Sequence[str],
    *,
    source: str,
    client: str,
    now: datetime,
    awaiting: bool = False,
    actor: str = "",
) -> None:
    """Tell ``user`` in their own Inbox that rules which send mail were added, changed or turned
    on (``awaiting``: they were stored OFF and need the owner's confirmation in webmail).
    ``lines`` are the rules, one plain line each (``rules.changes.describe``);
    ``source`` says through what ("webmail", "an email program (EWS)"); ``client`` is the address
    and program of the request; ``actor`` is the account that signed in to make the change when
    that is not ``user`` itself (an impersonating account). Delivered with ``hooks=False``, so no
    rule can carry it out.

    Every other admin gets a notice of their own, which names the account and says of the rules what
    Admin > Forwarding shows: whoever took the account over can delete the owner's."""
    listed = "\n".join(clean(line, 400) for line in lines[:20])
    by = f", by {clean(actor, 120)} acting on this mailbox" if actor else ""
    more = f"\n  ... and {len(lines) - 20} more" if len(lines) > 20 else ""
    owner = clean(user.primary_address)
    said = (
        f"At {_when(now)} a rule on {owner} that sends mail was "
        f"{'added or changed' if awaiting else 'added, changed or turned on,'} through "
        f"{clean(source)}{by}.\n"
        f"From: {clean(client) or 'an unknown address'}\n\n"
        f"{listed}{more}\n\n"
    )
    if awaiting:
        notice = Notice(
            kind="sending-rule",
            subject="A rule that sends your mail on is waiting for your confirmation",
            body=(
                f"{said}"
                "Because two-step sign-in is on, the rule is stored OFF and sends nothing yet. "
                "To turn it on, open webmail, Settings, Rules, and confirm it with your password "
                "and a code; to refuse it, delete it there or in your mail program.\n"
                "If you did not do this, someone else may have your password: change it now and "
                "tell your administrator.\n"
            ),
            user=user.primary_address,
            detail="awaiting confirmation",
        )
    else:
        notice = Notice(
            kind="sending-rule",
            subject="A rule that sends your mail on was added or turned on",
            body=(
                f"{said}"
                "To undo it: open webmail, Settings, Rules, and turn the rule off or delete it "
                "(or do the same in the rules of your mail program).\n"
                "If you did not do this, someone else may have your password: change it now, "
                "turn on two-step sign-in, and tell your administrator.\n"
            ),
            user=user.primary_address,
            detail="added or turned on",
        )
    send(session, [user], notice)
    for_admins = Notice(
        kind="sending-rule",
        subject=(
            f"Sending rule {'waiting for its owner' if awaiting else 'added or turned on'}: "
            f"{clean(owner, 80)}"
        ),
        body=(
            f"{said}"
            + (
                "The rule is stored OFF until the owner confirms it in webmail, with a password "
                "and a code. "
                if awaiting
                else "The owner was told as well. "
            )
            + "Admin > Forwarding lists every rule that sends mail, and can block forwarding to "
            "outside addresses.\n"
            "If the owner did not do this, someone else may have their password: reset it under "
            "Admin > Users.\n"
        ),
    )
    # (one event, one push: these go to the Inboxes alone)
    _store(session, [admin for admin in active_admins(session) if admin.id != user.id], for_admins)


def sending_cap_reached(session: Session, user: User, cap: int) -> None:
    """Tell ``user`` in their own Inbox that their rules reached the hourly limit and that the
    messages after it are not sent (once an hour; the caller keeps that count). Delivered with
    ``hooks=False``, so no rule can carry it out."""
    notice = Notice(
        kind="sending-cap",
        subject="Your rules reached the hourly limit for sending mail",
        body=(
            f"Your rules on {clean(user.primary_address)} have sent {cap} messages to addresses "
            "outside this server in the last hour, which is the limit. Until the hour has "
            "passed the rules' forwards, redirects and automatic replies to outside addresses "
            "are not sent; the messages themselves still arrive in your Inbox.\n"
            "If a rule is sending more than you expect, open webmail, Settings, Rules, and turn "
            "it off. If you did not make these rules, someone else may have your password: "
            "change it now and tell your administrator.\n"
        ),
    )
    send(session, [user], notice)
