"""Revocable device credentials for accounts with two-step sign-in."""

from __future__ import annotations

import hmac
import secrets

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from .models import AppPassword, User, WebTotp

MAX_LABEL = 64
MAX_PASSWORDS = 20


def _digest(user: User, password: str) -> str:
    # Only server-generated, 192-bit secrets. Bind each to the current mailbox password
    # hash so even a password reset outside the application invalidates the credential.
    return hmac.digest(user.password_hash.encode(), password.encode(), "sha256").hex()


def list_passwords(session: Session, user_id: int) -> list[AppPassword]:
    """The user's devices, oldest first. The cleartext cannot be recovered."""
    return list(
        session.scalars(
            select(AppPassword)
            .where(AppPassword.user_id == user_id)
            .order_by(AppPassword.created_at, AppPassword.id)
        )
    )


def issue(session: Session, user: User, label: str) -> str:
    """Issue a password after the web has checked both factors. Return it once."""
    if not user.is_active or not user.password_hash or session.get(WebTotp, user.id) is None:
        raise ValueError("Enable two-step sign-in before creating an app password.")
    label = label.strip()
    if not label or len(label) > MAX_LABEL or not label.isprintable():
        raise ValueError(f"Use a device name of 1 to {MAX_LABEL} printable characters.")
    if len(list_passwords(session, user.id)) >= MAX_PASSWORDS:
        raise ValueError(f"You already have {MAX_PASSWORDS} app passwords. Revoke one first.")
    password = secrets.token_urlsafe(24)
    session.add(AppPassword(user_id=user.id, label=label, digest=_digest(user, password)))
    session.flush()
    return password


def matching_id(session: Session, user: User, password: str) -> str | None:
    """Check the current set on every login, including requests with a warm password cache."""
    return session.scalar(
        select(AppPassword.id).where(
            AppPassword.user_id == user.id, AppPassword.digest == _digest(user, password)
        )
    )


def revoke(session: Session, user_id: int, password_id: str) -> bool:
    """Remove this user's device credential, if present."""
    result = session.execute(
        delete(AppPassword).where(AppPassword.user_id == user_id, AppPassword.id == password_id)
    )
    return bool(getattr(result, "rowcount", 0))


def replace_password(session: Session, user: User, new_hash: str) -> None:
    """Revoke all devices in the same transaction as the account password change."""
    user.password_hash = new_hash
    session.execute(delete(AppPassword).where(AppPassword.user_id == user.id))
