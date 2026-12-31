"""The one-time code an admin account needs to enrol its two-step sign-in.

An admin without two-step (a command-line ``grant-admin``, the first account, or a two-step reset
after a lost phone) could otherwise be taken by whoever holds its mailbox password: signing in
needs no code, and ``/settings/two-step`` let the session choose its own second factor. So for an
``is_admin`` account the enrolment needs a code that someone with the box (the command line) or an
admin with step-up (the panel's reset) hands over.

The code is 16 characters, shown in groups of four. Only its SHA-256 is kept, in ``server_setting``
under ``ADMIN_ENROL_<user id>``: bound to the account, valid one hour, spent by a successful
enrolment, replaced by a newer one. Five wrong tries burn it; each wrong try is an audit row. A
code is never in an audit row, a log line or a notice.
"""

from __future__ import annotations

import enum
import hashlib
import hmac
import json
import re
import secrets
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..store.models import AdminAudit, ServerSetting, User, WebTotp
from . import audit, notices
from .audit import CLI, Actor

KEY_PREFIX = "ADMIN_ENROL_"
TTL = timedelta(hours=1)
#: Wrong tries that burn the code.
MAX_WRONG = 5
#: Without a code pending, a refused try is audited at most this often per account.
NO_CODE_AUDIT_EVERY = timedelta(minutes=10)
_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
_LENGTH = 16
_STRIP = re.compile(r"[\s-]+")


class Verdict(enum.Enum):
    OK = "ok"
    WRONG = "wrong"
    #: No code is pending for the account (none issued, expired, spent or burnt).
    NO_CODE = "no-code"


def _key(user_id: int) -> str:
    return f"{KEY_PREFIX}{user_id}"


def _normal(typed: str) -> str:
    return _STRIP.sub("", typed[:64]).upper()


def _digest(code: str) -> str:
    return hashlib.sha256(code.encode()).hexdigest()


def pretty(code: str) -> str:
    return "-".join(code[i : i + 4] for i in range(0, len(code), 4))


def required(session: Session, user: User) -> bool:
    """Whether this account needs the code to enrol: an admin with no two-step yet."""
    return bool(user.is_admin) and session.get(WebTotp, user.id) is None


def waiting(session: Session, user: User) -> bool:
    """Whether this account was given a code and has yet to enrol with one: an admin who has not
    been able to open the admin so far (or no longer is, after a reset)."""
    return required(session, user) and session.get(ServerSetting, _key(user.id)) is not None


def issue(session: Session, user: User, *, actor: Actor = CLI, now: datetime | None = None) -> str:
    """Make a code for ``user`` (replacing any older one) and return it, once, in groups of four."""
    now = now or datetime.now(UTC)
    code = "".join(secrets.choice(_ALPHABET) for _ in range(_LENGTH))
    value = json.dumps({"hash": _digest(code), "until": (now + TTL).isoformat(), "wrong": 0})
    row = session.get(ServerSetting, _key(user.id))
    if row is None:
        session.add(ServerSetting(key=_key(user.id), value=value, is_secret=True))
    else:
        row.value, row.updated_at = value, now
    row_actor = actor.address
    session.flush()
    audit.record(
        session,
        action="admin-enrol-code",
        actor=row_actor,
        actor_id=actor.id,
        ip=actor.ip,
        target=user.primary_address,
        detail={"valid_minutes": int(TTL.total_seconds() // 60)},
    )
    return pretty(code)


def _refused(session: Session, user: User, ip: str, reason: str, wrong: int) -> None:
    audit.record(
        session,
        action="admin-enrol-refused",
        actor=user.primary_address,
        actor_id=user.id,
        ip=ip,
        target=user.primary_address,
        detail={"reason": reason, "wrong": wrong},
    )


def check(
    session: Session, user: User, typed: str, *, ip: str = "", now: datetime | None = None
) -> Verdict:
    """Judge a typed code. A wrong one is counted and audited; the fifth burns the code. A right
    one is NOT spent here: :func:`spend` does that once the enrolment itself succeeded."""
    now = now or datetime.now(UTC)
    row = session.get(ServerSetting, _key(user.id))
    state: dict[str, object] = {}
    if row is not None:
        try:
            loaded = json.loads(row.value)
            state = loaded if isinstance(loaded, dict) else {}
        except ValueError:
            state = {}
    try:
        until = datetime.fromisoformat(str(state.get("until")))
    except ValueError:
        until = None
    if row is None or until is None or until <= now or not isinstance(state.get("hash"), str):
        if row is not None:
            session.delete(row)
        recent = session.scalar(
            select(AdminAudit.id)
            .where(
                AdminAudit.action == "admin-enrol-refused",
                AdminAudit.actor_id == user.id,
                AdminAudit.at > now - NO_CODE_AUDIT_EVERY,
            )
            .limit(1)
        )
        if recent is None:
            _refused(session, user, ip, "no code pending", 0)
        return Verdict.NO_CODE
    if hmac.compare_digest(str(state["hash"]).encode(), _digest(_normal(typed)).encode()):
        return Verdict.OK
    wrong = int(str(state.get("wrong", 0))) + 1
    if wrong >= MAX_WRONG:
        session.delete(row)
        _refused(session, user, ip, "wrong code; the code is burnt", wrong)
        return Verdict.WRONG
    state["wrong"] = wrong
    row.value = json.dumps(state)
    _refused(session, user, ip, "wrong code", wrong)
    return Verdict.WRONG


def spend(session: Session, user: User) -> None:
    """The code did its work: it is gone."""
    row = session.get(ServerSetting, _key(user.id))
    if row is not None:
        session.delete(row)


def enrolled(session: Session, user: User, *, ip: str = "") -> None:
    """An admin turned two-step on: audit it and tell every admin."""
    audit.record(
        session,
        action="admin-enrolled",
        actor=user.primary_address,
        actor_id=user.id,
        ip=ip,
        target=user.primary_address,
    )
    notices.admin_enrolled(session, user, ip=ip)
