"""Two-step sign-in: the store functions behind it. Each runs inside ONE ``DbWork``
write transaction (``BEGIN IMMEDIATE``), which is what makes a code single-use and the guessing
budget exact when two requests race.

The path of a sign-in:

* :func:`begin_sign_in` -- the password was right. A user without two-step gets a session as
  before; a user with it gets a ``web_pending`` row (single use, five minutes) and no session; a
  user whose code step is locked gets neither.
* :func:`complete_sign_in` -- the code (or a recovery code) arrived. Right: the pending row goes
  and the session is made in the same transaction. Wrong: five wrong codes end the pending
  sign-in, and every wrong code counts in the user's budget. A pending sign-in is void once the
  user's password changed after its password step (``web_pending.pw_fp``, as for a session).
* :func:`enable_two_step` -- turning two-step on ends every OTHER session and pending sign-in of
  the user: they were made with the password alone, and the gate (which only asks whether the USER
  has two-step) would otherwise upgrade them to full sessions the moment the owner enrols.

The budget (per USER, never the IP limiter -- a few typos must not block the owner's phone and
Mac): :data:`WRONG_CODE_LIMIT` wrong codes lock the code step for 15 minutes, doubling with each
further lock up to 24 hours (``lock_level``). The count is a leaky bucket: one wrong code is
forgotten every :data:`FORGET_ONE_EVERY` (8 hours), so a few typos a day fade away, ten quick wrong
codes lock at once, and a guesser who paces the codes just under the limit keeps most of each
day's count and is locked within two days (a fixed window that started again each day let nine
guesses a day go on for ever). Only a
right code resets the level; a right password does not. Recovery codes count against the same
budget, and so do wrong codes typed to turn two-step off.

A TOTP code is accepted once: ``last_used_step`` moves forward with ``UPDATE ... WHERE
last_used_step < :step`` and the update must change a row.
"""

from __future__ import annotations

import enum
import hmac
import json
import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import delete, update
from sqlalchemy.orm import Session

from ...store import User, WebPending, WebSession, WebTotp
from . import totp
from .sessions import (
    NewSession,
    create_session,
    new_session_token,
    password_fingerprint,
    purge_expired,
)

logger = logging.getLogger(__name__)

PENDING_LIFETIME = timedelta(minutes=5)
#: Wrong codes that end one pending sign-in.
PENDING_ATTEMPTS = 5
#: Wrong codes within the window that lock the user's code step.
WRONG_CODE_LIMIT = 10
#: One wrong code leaves the count this often (the bucket leaks three a day).
FORGET_ONE_EVERY = timedelta(hours=8)
LOCK_BASE = timedelta(minutes=15)
LOCK_MAX = timedelta(hours=24)
#: A typed code is cut to this many characters before it is looked at.
MAX_CODE_LENGTH = 64


def lock_duration(level: int) -> timedelta:
    """How long the lock at ``level`` (0 = the first) lasts: 15 minutes, doubling, at most 24 h."""
    return min(LOCK_BASE * 2 ** min(level, 16), LOCK_MAX)


class CodeVerdict(enum.Enum):
    ACCEPTED = "accepted"
    WRONG = "wrong"
    #: The code step is locked (it was, or this wrong code just locked it).
    LOCKED = "locked"


def _utc(moment: datetime | None) -> datetime:
    return moment if moment is not None else datetime.now(UTC)


def _stored_recovery_hashes(row: WebTotp) -> list[str]:
    try:
        loaded = json.loads(row.recovery_hashes)
    except ValueError:
        return []
    return [h for h in loaded if isinstance(h, str)] if isinstance(loaded, list) else []


def _use_recovery_code(row: WebTotp, typed: str) -> bool:
    """Spend the recovery code ``typed`` is, if it is one (every stored hash is compared)."""
    wanted = totp.recovery_hash(typed).encode()
    stored = _stored_recovery_hashes(row)
    found: int | None = None
    for index, digest in enumerate(stored):
        if hmac.compare_digest(digest.encode(), wanted):
            found = index
    if found is None:
        return False
    del stored[found]
    row.recovery_hashes = json.dumps(stored)
    return True


def _use_totp_code(session: Session, row: WebTotp, typed: str, now: datetime) -> bool:
    step = totp.match_step(row.secret, typed, now)
    if step is None:
        return False
    result = session.execute(
        update(WebTotp)
        .where(WebTotp.user_id == row.user_id, WebTotp.last_used_step < step)
        .values(last_used_step=step)
    )
    return bool(
        getattr(result, "rowcount", 0)
    )  # no row changed: that code (or a later one) was used


def check_code(session: Session, row: WebTotp, typed: str, now: datetime, who: str) -> CodeVerdict:
    """Judge a typed code against the user's two-step and keep the budget. ``who`` names the user
    for the log. The caller's transaction commits the result."""
    if row.locked_until is not None and row.locked_until > now:
        return CodeVerdict.LOCKED
    typed = typed[:MAX_CODE_LENGTH]
    if totp.looks_like_totp_code(typed):
        accepted = _use_totp_code(session, row, typed, now)
    else:
        accepted = _use_recovery_code(row, typed)
    if accepted:
        row.fail_count = 0
        row.fail_window_start = None
        row.locked_until = None
        row.lock_level = 0
        return CodeVerdict.ACCEPTED
    # ``fail_window_start`` is when the count last leaked (or its first wrong code).
    if row.fail_window_start is None or not row.fail_count:
        row.fail_window_start = now
        row.fail_count = 0
    else:
        forgotten = int((now - row.fail_window_start) / FORGET_ONE_EVERY)
        if forgotten:
            row.fail_count = max(0, row.fail_count - forgotten)
            row.fail_window_start += forgotten * FORGET_ONE_EVERY
    row.fail_count += 1
    if row.fail_count >= WRONG_CODE_LIMIT:
        locked_until = now + lock_duration(row.lock_level)
        row.locked_until = locked_until
        logger.warning(
            "web two-step locked for %s until %s (lock level %d)",
            who,
            locked_until.isoformat(timespec="seconds"),
            row.lock_level,
        )
        row.lock_level += 1
        row.fail_count = 0
        row.fail_window_start = None
        return CodeVerdict.LOCKED
    logger.warning("web two-step: wrong code after a correct password for %s", who)
    return CodeVerdict.WRONG


# ---- sign-in ---------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class PendingSignIn:
    """The password step passed and a code is awaited: the value of the pending cookie."""

    cookie_value: str
    expires_at: datetime


@dataclass(frozen=True, slots=True)
class TwoStepLocked:
    until: datetime


def has_two_step(session: Session, user_id: int) -> bool:
    return session.get(WebTotp, user_id) is not None


def begin_sign_in(
    session: Session,
    *,
    user_id: int,
    password_hash: str,
    keep: bool,
    next_path: str | None,
    user_agent: str,
    ip: str | None,
    now: datetime | None = None,
) -> NewSession | PendingSignIn | TwoStepLocked | None:
    """What a correct password leads to (``None``: the user is gone or inactive)."""
    now = _utc(now)
    row = session.get(WebTotp, user_id)
    if row is None:
        return create_session(
            session,
            user_id=user_id,
            password_hash=password_hash,
            keep=keep,
            user_agent=user_agent,
            ip=ip,
        )
    user = session.get(User, user_id)
    if user is None or not user.is_active:
        return None
    if row.locked_until is not None and row.locked_until > now:
        return TwoStepLocked(row.locked_until)
    purge_expired(session, now)
    value, id_hash = new_session_token()
    expires_at = now + PENDING_LIFETIME
    session.add(
        WebPending(
            id_hash=id_hash,
            user_id=user_id,
            created_at=now,
            expires_at=expires_at,
            keep=keep,
            next=next_path,
            ip=ip,
            attempts=0,
            pw_fp=password_fingerprint(password_hash),
        )
    )
    return PendingSignIn(value, expires_at)


class StepStatus(enum.Enum):
    SIGNED_IN = "signed-in"
    WRONG = "wrong"
    #: Too many wrong codes in this one sign-in: it is over, the password is needed again.
    ENDED = "ended"
    LOCKED = "locked"
    #: No such pending sign-in (never made, used, expired, or its user is gone).
    GONE = "gone"


@dataclass(frozen=True, slots=True)
class StepResult:
    status: StepStatus
    new_session: NewSession | None = None
    address: str = ""
    next_path: str | None = None
    locked_until: datetime | None = None


def _password_unchanged(pending: WebPending, user: User) -> bool:
    """The pending sign-in's password step used the user's CURRENT password. A row made before
    ``pw_fp`` existed has none and is treated as changed: the user types the password again."""
    return pending.pw_fp is not None and hmac.compare_digest(
        pending.pw_fp.encode(), password_fingerprint(user.password_hash).encode()
    )


def pending_exists(session: Session, id_hash: str, now: datetime | None = None) -> bool:
    row = session.get(WebPending, id_hash)
    if row is None or row.expires_at <= _utc(now):
        return False
    user = session.get(User, row.user_id)
    return user is not None and _password_unchanged(row, user)


def complete_sign_in(
    session: Session,
    id_hash: str,
    code: str,
    *,
    user_agent: str,
    ip: str | None,
    now: datetime | None = None,
) -> StepResult:
    """Take the code of a pending sign-in (a TOTP code or a recovery code)."""
    now = _utc(now)
    pending = session.get(WebPending, id_hash)
    if pending is None:
        return StepResult(StepStatus.GONE)
    row = session.get(WebTotp, pending.user_id)
    user = session.get(User, pending.user_id)
    if pending.expires_at <= now or row is None or user is None or not user.is_active:
        session.delete(pending)
        return StepResult(StepStatus.GONE)
    if not _password_unchanged(pending, user):  # changed since its password step: start again
        session.delete(pending)
        return StepResult(StepStatus.GONE)
    who = f"{user.primary_address} from {ip or 'an unknown address'}"
    verdict = check_code(session, row, code, now, who)
    if verdict is CodeVerdict.LOCKED:
        session.delete(pending)
        return StepResult(StepStatus.LOCKED, locked_until=row.locked_until)
    if verdict is CodeVerdict.WRONG:
        pending.attempts += 1
        if pending.attempts >= PENDING_ATTEMPTS:
            session.delete(pending)
            return StepResult(StepStatus.ENDED)
        return StepResult(StepStatus.WRONG)
    keep, next_path = pending.keep, pending.next
    session.delete(pending)
    # ``user.password_hash`` is the hash the pending row was made with (checked above, in this
    # same transaction), so the session's ``pw_fp`` is the pending row's.
    new = create_session(
        session,
        user_id=user.id,
        password_hash=user.password_hash,
        keep=keep,
        user_agent=user_agent,
        ip=ip,
    )
    if new is None:
        return StepResult(StepStatus.GONE)
    return StepResult(
        StepStatus.SIGNED_IN, new_session=new, address=user.primary_address, next_path=next_path
    )


# ---- setup and turning off ---------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class TwoStepStatus:
    enabled: bool
    enabled_at: datetime | None = None
    recovery_codes_left: int = 0
    locked_until: datetime | None = None


def two_step_status(session: Session, user_id: int) -> TwoStepStatus:
    row = session.get(WebTotp, user_id)
    if row is None:
        return TwoStepStatus(False)
    return TwoStepStatus(True, row.enabled_at, len(_stored_recovery_hashes(row)), row.locked_until)


def enable_two_step(
    session: Session,
    user_id: int,
    secret: str,
    code: str,
    now: datetime | None = None,
    *,
    keep_session: str | None = None,
) -> list[str] | None:
    """Turn two-step on when ``code`` is right for ``secret``; the ten recovery codes (shown
    once; only their hashes are kept), or ``None`` (wrong code, bad secret, or already on).

    In the same transaction every other web session and pending sign-in of the user ends: they
    were made without a second factor (a password alone, possibly an attacker's), and from now on
    the session gate lets any session of a user WITH two-step in. ``keep_session`` is the
    ``id_hash`` of the enrolling session, which has just proved a code; ``None`` keeps none."""
    now = _utc(now)
    if (
        session.get(User, user_id) is None
        or session.get(WebTotp, user_id) is not None
        or not totp.is_valid_secret(secret)
    ):
        return None
    step = totp.match_step(secret, code[:MAX_CODE_LENGTH], now)
    if step is None:
        return None
    codes = [totp.new_recovery_code() for _ in range(totp.RECOVERY_CODE_COUNT)]
    session.add(
        WebTotp(
            user_id=user_id,
            secret=secret,
            enabled_at=now,
            last_used_step=step,  # the code that confirmed the setup cannot sign anyone in
            recovery_hashes=json.dumps([totp.recovery_hash(c) for c in codes]),
        )
    )
    others = delete(WebSession).where(WebSession.user_id == user_id)
    if keep_session is not None:
        others = others.where(WebSession.id_hash != keep_session)
    ended = session.execute(others)
    session.execute(delete(WebPending).where(WebPending.user_id == user_id))
    count = getattr(ended, "rowcount", 0)
    if count:
        logger.info("web two-step turned on: ended %d other session(s) of user %d", count, user_id)
    return codes


def check_second_factor(
    session: Session, user_id: int, code: str, who: str, now: datetime | None = None
) -> CodeVerdict:
    """Judge the code typed to confirm a sensitive change: accepted at once when the user has no
    two-step, else :func:`check_code` (the same budget and lock as a sign-in; a TOTP code or a
    recovery code is spent by being accepted)."""
    row = session.get(WebTotp, user_id)
    if row is None:
        return CodeVerdict.ACCEPTED
    return check_code(session, row, code, _utc(now), who)


def disable_two_step(
    session: Session, user_id: int, code: str, who: str, now: datetime | None = None
) -> CodeVerdict:
    """Turn two-step off when ``code`` is right (it counts in the budget like a sign-in's)."""
    now = _utc(now)
    row = session.get(WebTotp, user_id)
    if row is None:
        return CodeVerdict.ACCEPTED
    verdict = check_code(session, row, code, now, who)
    if verdict is CodeVerdict.ACCEPTED:
        session.delete(row)
    return verdict
