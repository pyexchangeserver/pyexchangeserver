"""Reading the iMIP mail a test caused: what reached a local Inbox, what was queued for outside."""

from __future__ import annotations

import json

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.store import (
    Item,
    OutboundMessage,
    SpecialFolder,
    session_scope,
)
from pyexchangeserver.store.service import folder_by_role
from scenarios.devices import Mail, _mail

from .support import Account


def delivered(factory: sessionmaker[Session], who: Account) -> list[Mail]:
    """The meeting messages (requests, updates, cancellations, answers) a local mailbox has
    received, oldest first: the ones in its Inbox and the ones a newer message retired."""
    with session_scope(factory) as session:
        folders = [
            folder_by_role(session, who.mailbox_id, role)
            for role in (SpecialFolder.INBOX, SpecialFolder.DELETED)
        ]
        rows = session.scalars(
            select(Item)
            .where(
                Item.folder_id.in_([f.id for f in folders if f is not None]),
                Item.message_class.startswith("IPM.Schedule.Meeting"),
            )
            .order_by(Item.id)
        ).all()
        return [_mail(bytes(row.mime_blob or b""), [who.address]) for row in rows]


def queued(factory: sessionmaker[Session]) -> list[Mail]:
    """Every iMIP message queued for the outside world (no local mailbox), oldest first."""
    with session_scope(factory) as session:
        rows = session.scalars(select(OutboundMessage).order_by(OutboundMessage.id)).all()
        return [
            _mail(bytes(row.mime_blob), json.loads(row.envelope_to), row.envelope_from)
            for row in rows
        ]


def summary(mail: Mail) -> tuple[str, int, list[str]]:
    """``(METHOD, SEQUENCE, sorted attendee addresses)`` -- what the parity tests compare."""
    return mail.method, mail.sequence, sorted(a.lower() for a in mail.attendees())
