"""Dev-instance seed data for the admin: the first seeded account becomes the admin, so
``scripts/web_dev_instance.py`` gives an admin to try (``scripts/web_dev_totp.py`` then gives it
the two-step the admin asks for). Goes through :mod:`adminops.roles`, as the CLI does."""

from __future__ import annotations

from sqlalchemy.orm import Session

from ...adminops import roles
from ...store import Mailbox, User


def seed(session: Session, mailbox: Mailbox, *, address: str, peer: str) -> None:
    """Make the account admin while there is no admin yet (the first user seeded)."""
    if roles.list_admins(session):
        return
    user = session.get(User, mailbox.owner_user_id)
    if user is not None:
        roles.grant_admin(session, user, strict=False)
