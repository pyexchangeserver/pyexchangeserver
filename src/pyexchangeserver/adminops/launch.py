"""What the Dashboard's launch checklist can learn from the database.

The items that need the helper (backups, alerts) are judged from its status in the web layer. Here:
is MX published (the Domains panel's last live check), has an inbound test mail arrived, has an
outbound test been sent, and does anyone beside the admins have a mailbox. Read only; the answers
are plain booleans and a count, never an address or a message.
"""

from __future__ import annotations

import json
from dataclasses import dataclass

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..store.models import AdminAudit, MailDomain, MailProbe, User
from .mailtest import ACTION as OUTBOUND_TEST_ACTION


@dataclass(frozen=True)
class LaunchFacts:
    domains: int
    mx_published: bool
    inbound_arrived: bool
    outbound_sent: bool
    #: active accounts that are not admins
    people: int


def _mx_ok(checks: str) -> bool:
    """Whether a domain's stored live check found its MX record right (the Domains panel stores
    ``{"ok": n, "of": n, "mx": bool}`` in ``mail_domain.checks_json``)."""
    try:
        data = json.loads(checks)
    except ValueError:
        return False
    return isinstance(data, dict) and data.get("mx") is True


def read_facts(session: Session) -> LaunchFacts:
    mx = False
    domains = 0
    for (checks,) in session.execute(select(MailDomain.checks_json)):
        domains += 1
        if checks and not mx:
            mx = _mx_ok(checks)
    inbound = (
        session.scalar(
            select(func.count()).select_from(MailProbe).where(MailProbe.received_at.is_not(None))
        )
        or 0
    ) > 0
    outbound = (
        session.scalar(
            select(func.count())
            .select_from(AdminAudit)
            .where(AdminAudit.action == OUTBOUND_TEST_ACTION)
        )
        or 0
    ) > 0
    people = (
        session.scalar(
            select(func.count())
            .select_from(User)
            .where(User.is_active.is_(True), User.is_admin.is_(False), User.password_hash != "")
        )
        or 0
    )
    return LaunchFacts(domains, mx, inbound, outbound, people)
