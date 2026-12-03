"""Seed data for the throwaway local instance (``scripts/web_dev_instance.py``), one module per app.

Each app's module defines ``seed(session, mailbox, *, address, peer)`` and is called once per
seeded user, inside the script's transaction, through ``store.service`` and the shared modules (so
what is seeded is what the phone and the Mac would see). The five modules start nearly empty: each
app fills in its own (Mail: HTML mail, threads, the hostile corpus; Calendar: events with
repeats and a meeting; ...). The list below is fixed; nothing is added to it when an app grows
seed data (the admin is the one module that is not an app).

Only the dev instance imports this package; the server never does.
"""

from __future__ import annotations

from collections.abc import Callable

from sqlalchemy.orm import Session

from ...store import Mailbox
from . import admin, calendar, contacts, mail, notes, reminders

#: ``seed(session, mailbox, *, address, peer)``: ``address`` is the user's, ``peer`` the other
#: seeded user's (a sender for the mailbox's mail).
Seeder = Callable[..., None]

SEEDERS: tuple[tuple[str, Seeder], ...] = (
    ("mail", mail.seed),
    ("calendar", calendar.seed),
    ("contacts", contacts.seed),
    ("reminders", reminders.seed),
    ("notes", notes.seed),
    ("admin", admin.seed),  # last: the first seeded account becomes the admin
)


def seed_all(session: Session, mailbox: Mailbox, *, address: str, peer: str) -> None:
    """Run every app's seed function for one user's mailbox."""
    for _name, seed in SEEDERS:
        seed(session, mailbox, address=address, peer=peer)
