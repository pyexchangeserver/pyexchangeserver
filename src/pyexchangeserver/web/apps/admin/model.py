"""The admin elevation, as store functions (each runs inside ONE ``DbWork`` write transaction).

The window columns live on ``web_session`` (``admin_until``, ``admin_absolute_until``,
``sudo_until``); the gate (:mod:`.gate`) reads them with the session on every request. What this
module writes is the part that must be atomic: a second-factor check, its budget, its audit row
and the new window, together.

WRITE TABLE (README, "What each app package has"). Server administration, not mailbox data: EWS
and EAS have no counterpart, so there is no parity test. ``second_factor`` writes the second
factor's budget and, on success, the ``web_session`` window columns (``admin_until``,
``admin_absolute_until``, ``sudo_until``); ``refuse`` writes only an audit row; ``slide`` moves
``admin_until`` forward; ``leave`` ends the window. ``recent_audit``, ``audit_page``,
``audit_verify`` and ``audit_csv`` only read the audit log. ``tests/web/admin`` pins each.

Every outcome is an audit row, the refused ones too (``admin-elevate-refused``,
``admin-stepup-refused``). A code, a password or a user agent is never in the detail the way it
was typed: the user agent is capped and the audit module redacts any key that names a secret.
"""

from __future__ import annotations

import enum
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from ....adminops import audit, notices
from ....adminops.audit import Actor
from ....store.models import AdminAudit, User, WebSession, WebTotp
from ...core.sessions import NewSession, rotate_session
from ...core.twostep import CodeVerdict, check_code

#: The elevation ends after this long without an admin request (sliding) ...
IDLE_LIMIT = timedelta(minutes=30)
#: ... and in any case this long after it began.
ABSOLUTE_LIMIT = timedelta(hours=8)
#: A sensitive action needs a password and code this recently.
SUDO_WINDOW = timedelta(minutes=5)
#: The idle window is written at most this often (the same economy as ``last_seen_at``).
SLIDE_INTERVAL = timedelta(minutes=1)
USER_AGENT_DETAIL = 120


class StepKind(enum.Enum):
    ELEVATE = "elevate"
    STEP_UP = "stepup"


class StepOutcome(enum.Enum):
    OK = "ok"
    WRONG = "wrong"
    LOCKED = "locked"
    #: The account has no two-step: it must set it up first.
    NO_TWO_STEP = "no-two-step"
    #: The session, the account or the role is gone (or, for a step-up, not elevated).
    GONE = "gone"


def _actor(user: User, ip: str) -> Actor:
    return Actor(address=user.primary_address, id=user.id, ip=ip)


#: Reasons that cost the client nothing to repeat (no argon2 ran): one audit row per address per
#: window, so a blocked client cannot bury the real rows.
THROTTLED_REASONS = frozenset({"address blocked", "too many checks"})
REFUSAL_WINDOW = timedelta(minutes=10)


def _already_recorded(
    session: Session, *, action: str, ip: str, reason: str, now: datetime
) -> bool:
    recent = session.scalars(
        select(AdminAudit.detail)
        .where(
            AdminAudit.action == action, AdminAudit.ip == ip, AdminAudit.at > now - REFUSAL_WINDOW
        )
        .limit(50)
    )
    return any(f'"reason": "{reason}"' in d or f'"reason":"{reason}"' in d for d in recent)


def refuse(
    session: Session, *, user_id: int, kind: StepKind, ip: str, user_agent: str, reason: str
) -> None:
    """Write the audit row of a refused elevation or step-up (the password step failed). A blocked
    address or "too many checks" is written once per address per ten minutes."""
    user = session.get(User, user_id)
    if user is None:
        return
    if reason in THROTTLED_REASONS and _already_recorded(
        session, action=f"admin-{kind.value}-refused", ip=ip, reason=reason, now=datetime.now(UTC)
    ):
        return
    actor = _actor(user, ip)
    audit.record(
        session,
        action=f"admin-{kind.value}-refused",
        actor=actor.address,
        actor_id=actor.id,
        ip=ip,
        target=user.primary_address,
        detail={"reason": reason, "agent": user_agent[:USER_AGENT_DETAIL]},
    )


def second_factor(
    session: Session,
    *,
    id_hash: str,
    user_id: int,
    code: str,
    kind: StepKind,
    ip: str,
    user_agent: str,
    now: datetime | None = None,
) -> tuple[StepOutcome, NewSession | None]:
    """The code step of an elevation or a step-up, after the password was right.

    The code is judged with :func:`~pyexchangeserver.web.core.twostep.check_code`: the same budget
    (ten wrong codes in 24 h lock the account's code step), a TOTP step used once and recovery
    codes single-use. A right code opens the window; a wrong one is an audit row.

    A right code also ROTATES the session: the window is on a new row with a new id and a
    new CSRF secret, the old row is deleted in the same transaction, and the new cookie value is
    returned. A copy of the old cookie (stolen at webmail trust) is dead, and nothing that was
    authenticated at the lower trust carries the higher one.
    """
    now = now or datetime.now(UTC)
    user = session.get(User, user_id)
    row = session.get(WebSession, id_hash)
    if user is None or row is None or row.user_id != user_id or not user.is_active:
        return StepOutcome.GONE, None
    if not user.is_admin:
        return StepOutcome.GONE, None
    if kind is StepKind.STEP_UP and not _elevated(row, now):
        return StepOutcome.GONE, None
    totp_row = session.get(WebTotp, user_id)
    if totp_row is None:
        refuse(
            session,
            user_id=user_id,
            kind=kind,
            ip=ip,
            user_agent=user_agent,
            reason="no two-step",
        )
        return StepOutcome.NO_TWO_STEP, None
    who = f"{user.primary_address} from {ip or 'an unknown address'}"
    verdict = check_code(session, totp_row, code, now, who)
    if verdict is not CodeVerdict.ACCEPTED:
        reason = "code step locked" if verdict is CodeVerdict.LOCKED else "wrong code"
        refuse(session, user_id=user_id, kind=kind, ip=ip, user_agent=user_agent, reason=reason)
        outcome = StepOutcome.LOCKED if verdict is CodeVerdict.LOCKED else StepOutcome.WRONG
        return outcome, None
    if kind is StepKind.ELEVATE:
        # Before this elevation's own audit row: "seen before" is about the earlier ones.
        notices.elevation_from_new_address(session, user, ip, user_agent, now)
        absolute = now + ABSOLUTE_LIMIT
        row.admin_absolute_until = absolute
        row.admin_until = min(now + IDLE_LIMIT, absolute)
    row.sudo_until = now + SUDO_WINDOW
    actor = _actor(user, ip)
    audit.record(
        session,
        action=f"admin-{kind.value}",
        actor=actor.address,
        actor_id=actor.id,
        ip=ip,
        target=user.primary_address,
        detail={"agent": user_agent[:USER_AGENT_DETAIL]},
    )
    return StepOutcome.OK, rotate_session(session, id_hash)


def _elevated(row: WebSession, now: datetime) -> bool:
    return (
        row.admin_until is not None
        and row.admin_absolute_until is not None
        and row.admin_until > now
        and row.admin_absolute_until > now
    )


def slide(session: Session, id_hash: str, now: datetime | None = None) -> None:
    """Push the idle end of the elevation to ``now`` + 30 minutes (never past the absolute end)."""
    now = now or datetime.now(UTC)
    row = session.get(WebSession, id_hash)
    if row is None or not _elevated(row, now) or row.admin_absolute_until is None:
        return
    row.admin_until = min(now + IDLE_LIMIT, row.admin_absolute_until)


def leave(session: Session, id_hash: str, user_id: int, ip: str = "") -> None:
    """End this session's elevation and step-up window (the webmail session stays)."""
    row = session.get(WebSession, id_hash)
    if row is None or row.user_id != user_id:
        return
    was = row.admin_until is not None
    row.admin_until = row.admin_absolute_until = row.sudo_until = None
    user = session.get(User, user_id)
    if was and user is not None:
        audit.record(
            session,
            action="admin-leave",
            actor=user.primary_address,
            actor_id=user.id,
            ip=ip,
            target=user.primary_address,
        )


@dataclass(frozen=True)
class AuditLine:
    """One audit row as the dashboard shows it (plain values; every text is hostile input)."""

    at: datetime
    actor: str
    action: str
    target: str


def recent_audit(session: Session, limit: int = 6) -> list[AuditLine]:
    rows = session.scalars(select(AdminAudit).order_by(AdminAudit.id.desc()).limit(limit)).all()
    return [AuditLine(r.at, r.actor, r.action, r.target) for r in rows]


@dataclass(frozen=True)
class AuditRecord:
    """One audit row for the Audit log panel (plain values; every text is hostile input)."""

    id: int
    at: datetime
    actor: str
    ip: str
    action: str
    target: str
    detail: str


def audit_page(
    session: Session, f: audit.Filter, limit: int, offset: int
) -> tuple[list[AuditRecord], int, list[str]]:
    rows, total = audit.search(session, f, limit=limit, offset=offset)
    records = [AuditRecord(r.id, r.at, r.actor, r.ip, r.action, r.target, r.detail) for r in rows]
    return records, total, audit.actions_seen(session)


def audit_verify(session: Session, anchors: Sequence[audit.Anchor] = ()) -> audit.Verification:
    return audit.verify(session, anchors)


def audit_csv(session: Session, f: audit.Filter) -> str:
    return audit.export(session, f)
