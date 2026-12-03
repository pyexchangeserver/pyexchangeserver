"""What can reach an account: its devices, its sync state, its web sign-ins, its two-step sign-in.

Plain functions over a ``Session``, shared by the Users panel and the CLI (``remove-device``,
``reset-sync``, ``web-sessions-revoke``, ``web-totp-reset``). Each state change writes ONE audit
row in the caller's transaction. A refusal is an :class:`AccountError` and nothing has changed.
Only counts, device types and times are read; no item and no secret is ever returned.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from ..store import Device, User, WebPending, WebSession, remove_devices, roll_sync_epoch
from ..store.models import WebTotp
from . import audit
from .accounts import AccountError, _not_self
from .audit import CLI, Actor


@dataclass(frozen=True)
class DeviceRow:
    id: int
    device_id: str
    device_type: str
    first_seen: datetime
    last_seen: datetime


@dataclass(frozen=True)
class SyncReset:
    address: str
    old_epoch: str
    new_epoch: str
    devices: int


def list_devices(session: Session, user_id: int) -> list[DeviceRow]:
    """The account's device partnerships, the most recently seen first."""
    rows = session.scalars(
        select(Device)
        .where(Device.user_id == user_id)
        .order_by(Device.last_seen_at.desc(), Device.id)
    )
    return [
        DeviceRow(d.id, d.device_id, d.device_type, d.first_sync_at, d.last_seen_at) for d in rows
    ]


def remove_device_rows(
    session: Session, user: User, *, device_id: str | None = None, actor: Actor = CLI
) -> int:
    """Remove one device partnership of ``user`` (by its client device id), or all of them.

    The next time a removed device connects it sets itself up again and syncs from the start.
    Returns how many were removed; nothing is audited when there were none.
    """
    found = remove_devices(session, user, device_id=device_id)
    if not found:
        return 0
    audit.record(
        session,
        action="device-remove",
        actor=actor.address,
        actor_id=actor.id,
        ip=actor.ip,
        target=user.primary_address,
        detail={"removed": found, "scope": "one" if device_id is not None else "all"},
    )
    return found


def reset_sync(session: Session, user: User, *, actor: Actor = CLI) -> SyncReset:
    """Roll the mailbox's sync epoch: every phone, Mac and EWS client of it starts over."""
    mailbox = user.mailbox
    if mailbox is None:
        raise AccountError(f"{user.primary_address} has no mailbox.")
    devices = (
        session.scalar(select(func.count()).select_from(Device).where(Device.user_id == user.id))
        or 0
    )
    old, new = roll_sync_epoch(session, mailbox)
    audit.record(
        session,
        action="sync-reset",
        actor=actor.address,
        actor_id=actor.id,
        ip=actor.ip,
        target=user.primary_address,
        detail={"devices": devices},
    )
    return SyncReset(user.primary_address, old, new, devices)


def _end_sessions(session: Session, user_id: int) -> int:
    ended = session.execute(delete(WebSession).where(WebSession.user_id == user_id))
    waiting = session.execute(delete(WebPending).where(WebPending.user_id == user_id))
    return (getattr(ended, "rowcount", 0) or 0) + (getattr(waiting, "rowcount", 0) or 0)


def revoke_web_sessions(session: Session, user: User, *, actor: Actor = CLI) -> int:
    """End the account's web sessions and sign-ins waiting for a code; how many."""
    _not_self(user, actor, "sign out")
    ended = _end_sessions(session, user.id)
    audit.record(
        session,
        action="web-sessions-revoke",
        actor=actor.address,
        actor_id=actor.id,
        ip=actor.ip,
        target=user.primary_address,
        detail={"ended": ended},
    )
    return ended


def reset_two_step(session: Session, user: User, *, actor: Actor = CLI) -> tuple[bool, int]:
    """Turn the account's web two-step off and end its web sessions: ``(was_on, ended)``."""
    _not_self(user, actor, "reset the two-step sign-in of")
    totp = session.get(WebTotp, user.id)
    if totp is not None:
        session.delete(totp)
        session.flush()
    ended = _end_sessions(session, user.id)
    audit.record(
        session,
        action="web-totp-reset",
        actor=actor.address,
        actor_id=actor.id,
        ip=actor.ip,
        target=user.primary_address,
        detail={"was_on": totp is not None, "ended": ended},
    )
    return totp is not None, ended
