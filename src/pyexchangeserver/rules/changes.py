"""What changed in the rules that send mail, and the notice the owner gets about it.

A rule that forwards, redirects or replies is the one kind of rule that can carry mail out of the
mailbox, so a change that adds, changes or enables one is told to the account in its own Inbox
(``docs/rules-editor.md``, T3). Both write paths use this: the webmail editor and EWS
``UpdateInboxRules`` take a :func:`snapshot` before they write and call :func:`notify` after, in
the same transaction. The notice is delivered by :mod:`pyexchangeserver.adminops.notices` with
``hooks=False``, so no rule (a forwarding one least of all) runs on it.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..store import InboxRule, Mailbox, WebTotp
from .safeguards import DESTINATION_KEYS, SENDING_KEYS


@dataclass(frozen=True, slots=True)
class SendingRule:
    """One rule's state as far as sending goes: ``actions`` are ``(key, destinations)`` in a fixed
    order (a reply carries its template id in place of destinations, which is never shown)."""

    name: str
    enabled: bool
    actions: tuple[tuple[str, tuple[str, ...]], ...]
    rule_id: str = ""
    #: What decides which messages reach the actions: the conditions, the exceptions and whether
    #: the rule stops the rules after it (a widened rule sends more).
    scope: str = ""
    #: Stored off until the owner confirms it in webmail (see :func:`notify`).
    awaiting: bool = False
    #: The enabled rules above it that end the rules after them (a stop rule, or one that deletes):
    #: a rule that stops shielding it lets more messages reach it.
    shields: frozenset[str] = frozenset()


def sending_actions(actions_json: str) -> tuple[tuple[str, tuple[str, ...]], ...]:
    try:
        actions = json.loads(actions_json or "[]")
    except ValueError:
        return ()
    found: list[tuple[str, tuple[str, ...]]] = []
    for action in actions if isinstance(actions, list) else []:
        if not isinstance(action, dict):
            continue
        for key in SENDING_KEYS:
            if key not in action:
                continue
            value = action[key]
            items = value if isinstance(value, list) else [value]
            found.append((key, tuple(sorted(str(item).strip().lower() for item in items))))
    return tuple(sorted(found))


def scope_of(rule: InboxRule) -> str:
    """The conditions and the stop flag of ``rule`` as one comparable text."""
    try:
        envelope = json.loads(rule.conditions_json or "{}")
    except ValueError:
        envelope = {"unreadable": rule.conditions_json}
    return json.dumps([envelope, bool(rule.is_stop)], sort_keys=True)


def two_step_on(session: Session, user_id: int) -> bool:
    """Whether the account has two-step sign-in (a second factor for webmail)."""
    return session.get(WebTotp, user_id) is not None


def ends_rules(rule: InboxRule) -> bool:
    """Whether a match on ``rule`` ends the rules after it (it stops them, or deletes)."""
    if rule.is_stop:
        return True
    try:
        actions = json.loads(rule.actions_json or "[]")
    except ValueError:
        return False
    return any(
        isinstance(a, dict) and (a.get("delete") is True or a.get("stop") is True) for a in actions
    )


def snapshot(session: Session, mailbox: Mailbox) -> dict[str, SendingRule]:
    """The mailbox's rules that send, by rule id."""
    session.flush()
    state: dict[str, SendingRule] = {}
    shielding: list[str] = []
    for rule in session.scalars(
        select(InboxRule)
        .where(InboxRule.mailbox_id == mailbox.id)
        .order_by(InboxRule.priority, InboxRule.id)
    ):
        actions = sending_actions(rule.actions_json)
        if actions:
            state[rule.rule_id] = SendingRule(
                rule.display_name,
                bool(rule.is_enabled),
                actions,
                rule.rule_id,
                scope_of(rule),
                bool(rule.awaiting_confirmation),
                frozenset(shielding),
            )
        if rule.is_enabled and ends_rules(rule):
            shielding.append(rule.rule_id)
    return state


def added_or_changed(
    before: dict[str, SendingRule], after: dict[str, SendingRule]
) -> list[SendingRule]:
    """The enabled rules of ``after`` that send and were not sending, or not enabled, or were
    sending something else or to other messages (its conditions, its stop flag, a rule above it that
    no longer ends the rules), in ``before``. Turning a rule off or deleting it
    is never one."""
    return [
        rule
        for rule_id, rule in after.items()
        if rule.enabled
        and (
            rule_id not in before
            or not before[rule_id].enabled
            or before[rule_id].actions != rule.actions
            or before[rule_id].scope != rule.scope
            or not before[rule_id].shields <= rule.shields
        )
    ]


def describe(rule: SendingRule) -> str:
    parts: list[str] = []
    for key, targets in rule.actions:
        shown = ", ".join(targets)
        if key == "forward":
            parts.append(f"forwards a copy to {shown}")
        elif key == "forwardAsAttachment":
            parts.append(f"forwards as an attachment to {shown}")
        elif key == "redirect":
            parts.append(f"redirects the original message to {shown}")
        else:
            parts.append("sends an automatic reply to the sender")
    name = rule.name.strip() or "(no name)"
    return f"  - {name}: {'; '.join(parts)}"


def notify(
    session: Session,
    mailbox: Mailbox,
    before: dict[str, SendingRule],
    *,
    source: str,
    client: str,
    now: datetime | None = None,
    hold: bool = False,
    actor: str = "",
) -> int:
    """Tell the owner about the rules that now send and did not before; returns how many rules the
    notice names (0: nothing was added, changed or enabled, so nothing is sent).

    ``hold`` is for a write that was authorized by the password alone (EWS): when the account has
    two-step on, the rules that were added, changed or enabled are stored OFF and marked
    awaiting confirmation; the owner turns them on in webmail with password and code, and the
    notice says so. ``actor`` is the authenticated account that made the change when it is not the
    mailbox's owner (EWS impersonation): the notice names it.
    A rule that was already waiting and is sent again unchanged stays waiting and is not told
    again."""
    after = snapshot(session, mailbox)
    changed = added_or_changed(before, after)
    if not changed:
        return 0
    moment = now or datetime.now(UTC)
    held = hold and two_step_on(session, mailbox.owner_user_id)
    rows = {
        rule.rule_id: rule
        for rule in session.scalars(select(InboxRule).where(InboxRule.mailbox_id == mailbox.id))
    }
    fresh = changed
    if held:
        for rule in changed:
            row = rows[rule.rule_id]
            row.is_enabled = False
            row.awaiting_confirmation = True
        fresh = [
            rule
            for rule in changed
            if not (
                (old := before.get(rule.rule_id)) is not None
                and old.awaiting
                and old.actions == rule.actions
                and old.scope == rule.scope
            )
        ]
        if not fresh:
            return 0
    else:
        for rule in changed:
            rows[rule.rule_id].sending_since = moment
    from ..adminops import notices  # (lazy: it imports the delivery)

    notices.sending_rules_changed(
        session,
        mailbox.owner,
        [describe(rule) for rule in fresh],
        source=source,
        client=client,
        now=moment,
        awaiting=held,
        actor=actor,
    )
    return len(fresh)


__all__ = ["DESTINATION_KEYS", "SendingRule", "added_or_changed", "notify", "snapshot"]
