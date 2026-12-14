"""The addresses a user forwards their own mail from (:class:`~.models.TrustedForwarder`).

Plain store functions over a session. What makes an address acceptable (a domain with a provider,
the limit of :data:`~pyexchangeserver.smtp.forwarders.MAX_FORWARDERS`) is the caller's to check:
the delivery path only ever reads, and reads what was stored.
"""

from __future__ import annotations

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from ..mailaddr import fold_address
from .models import TrustedForwarder


def list_forwarders(session: Session, user_id: int) -> list[str]:
    """The user's addresses, oldest first."""
    return list(
        session.scalars(
            select(TrustedForwarder.address)
            .where(TrustedForwarder.user_id == user_id)
            .order_by(TrustedForwarder.id)
        )
    )


def add_forwarder(session: Session, user_id: int, address: str, *, limit: int) -> bool:
    """List ``address`` for the user; False when the user already has ``limit`` addresses. An
    address that is listed already is a no-op (True)."""
    key = fold_address(address)
    held = list_forwarders(session, user_id)
    if key in held:
        return True
    if len(held) >= limit:
        return False
    session.add(TrustedForwarder(user_id=user_id, address=key))
    session.flush()
    return True


def remove_forwarder(session: Session, user_id: int, address: str) -> bool:
    """Take ``address`` off the user's list; whether it was there."""
    result = session.execute(
        delete(TrustedForwarder).where(
            TrustedForwarder.user_id == user_id,
            TrustedForwarder.address == fold_address(address),
        )
    )
    return bool(getattr(result, "rowcount", 0))
