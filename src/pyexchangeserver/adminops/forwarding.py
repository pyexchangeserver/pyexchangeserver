"""The admin's view of the rules that send mail, and the per-domain switch for outside forwarding.

``sending_rules`` lists every inbox rule that forwards, redirects or replies, on or off (an off rule
is one switch from sending, and one waiting for its owner's confirmation is one an email program
wrote for a two-step account): the user, the kind, the destinations, its state and since when
(``InboxRule.sending_since``, stamped when the rule gained or changed the sending action; empty for
a rule untouched since the column existed). Message content is never read
(``docs/rules-editor.md``, T18).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..rules.changes import sending_actions
from ..store import InboxRule, Mailbox
from ..store.models import MailDomain
from . import audit
from .audit import Actor

_KINDS = {
    "forward": "Forward",
    "forwardAsAttachment": "Forward as attachment",
    "redirect": "Redirect",
    "replyWithMessage": "Automatic reply",
}


@dataclass(frozen=True, slots=True)
class SendingRow:
    user: str
    rule: str
    kind: str
    destinations: tuple[str, ...]
    since: datetime | None
    #: ``"on"``, ``"off"`` or ``"awaiting"`` (stored off until the owner confirms it).
    state: str = "on"


def sending_rules(session: Session) -> list[SendingRow]:
    rows: list[SendingRow] = []
    rules = session.scalars(
        select(InboxRule).order_by(InboxRule.mailbox_id, InboxRule.priority, InboxRule.id)
    )
    for rule in rules:
        actions = sending_actions(rule.actions_json)
        if not actions:
            continue
        mailbox = session.get(Mailbox, rule.mailbox_id)
        if mailbox is None:
            continue
        for kind, targets in actions:
            rows.append(
                SendingRow(
                    user=mailbox.owner.primary_address,
                    rule=rule.display_name or "(no name)",
                    kind=_KINDS.get(kind, kind),
                    destinations=() if kind == "replyWithMessage" else targets,
                    since=rule.sending_since,
                    state="awaiting"
                    if rule.awaiting_confirmation
                    else "on"
                    if rule.is_enabled
                    else "off",
                )
            )
    return rows


def domain_switches(session: Session) -> list[tuple[int, str, bool]]:
    return [
        (row.id, row.name, bool(row.allow_outside_forwarding))
        for row in session.scalars(select(MailDomain).order_by(MailDomain.name))
    ]


def set_outside_forwarding(
    session: Session, domain_id: int, allowed: bool, *, actor: Actor
) -> bool:
    """Turn the switch for one domain; False when there is no such domain. Audited."""
    row = session.get(MailDomain, domain_id)
    if row is None:
        return False
    if bool(row.allow_outside_forwarding) != allowed:
        row.allow_outside_forwarding = allowed
        audit.record(
            session,
            action="forwarding-outside-on" if allowed else "forwarding-outside-off",
            actor=actor.address,
            actor_id=actor.id,
            ip=actor.ip,
            target=row.name,
        )
    return True
