"""The safeguards of the rules that send mail (forward, forward as attachment, redirect, reply).

One module, two moments, so that the webmail editor, the EWS ``UpdateInboxRules`` write path and
the delivery-time engine all apply the same limits (see ``docs/rules-editor.md`` for the threats):

* **write time** (:func:`normalize_destination`, :func:`check_destinations`,
  :func:`check_mailbox_cap`): a destination is one well-formed address that is not the mailbox's
  own, a rule names at most :data:`MAX_DESTINATIONS_PER_RULE`, a mailbox's rules at most
  :data:`MAX_DESTINATIONS_PER_MAILBOX`, and, when the admin has turned "allow forwarding to outside
  addresses" off for the mailbox's domain, no forward or redirect goes to an address that is not a
  user or alias of this server;
* **delivery time** (:func:`permitted_recipients`): the same domain switch again (a rule written
  before the switch flipped), mail that is spam or already in Junk is never sent on, and a mailbox
  sends at most :data:`HOURLY_SEND_CAP` rule messages an hour.

This module imports nothing from ``ews/`` (the engine imports it), only the store.
"""

from __future__ import annotations

import json
import logging
import re
import time
from collections.abc import Collection, Iterable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..content.headerguard import COMPAT32_POLICY, parse_headers
from ..content.mime import header_section
from ..mailaddr import domain_a_label, split_address
from ..store import InboxRule, Item, Mailbox, SpecialFolder, user_by_address
from ..store.models import MailDomain, OutboundMessage
from ..store.provisioning import normalize_alias_address
from ..store.service import folder_by_role

logger = logging.getLogger(__name__)

#: Distinct destinations one rule may name (all its sending actions together).
MAX_DESTINATIONS_PER_RULE = 5
#: Destinations all of a mailbox's rules may name.
MAX_DESTINATIONS_PER_MAILBOX = 20
#: Outside recipients of rule-sent messages a mailbox may send in one hour.
HOURLY_SEND_CAP = 100
HOUR = timedelta(hours=1)

#: The rule actions that send a message, by the key ``actions_json`` stores them under.
SENDING_KEYS = ("forward", "forwardAsAttachment", "redirect", "replyWithMessage")
#: The ones that name destinations (a reply goes to the sender of the message that matched).
DESTINATION_KEYS = ("forward", "forwardAsAttachment", "redirect")

_FORBIDDEN = re.compile(r"[\s<>,;:\"()\[\]\\\x00-\x1f\x7f-\x9f  ]")


class RuleProblemError(ValueError):
    """A rule that cannot be written: ``value`` is what was wrong (shown, never trusted)."""

    def __init__(self, message: str, value: str = "") -> None:
        super().__init__(message)
        self.message = message
        self.value = value


# --------------------------------------------------------------------------- write time


def normalize_destination(raw: object) -> str:
    """One destination in its stored spelling (the domain as its A-label, the local part as
    typed), or :class:`RuleProblemError`.

    Only a plain ``local@domain.tld`` mailbox passes: no display name, comment, quote, angle
    bracket, comma or semicolon (a second recipient), whitespace or control character (header
    injection), no IP literal, and at most 254 characters (64 for the local part).
    """
    text = raw.strip() if isinstance(raw, str) else ""
    shown = text[:80]
    if not text or len(text) > 254:
        raise RuleProblemError("An address must be between 1 and 254 characters.", shown)
    if _FORBIDDEN.search(text) or text.count("@") != 1 or text.endswith("."):
        raise RuleProblemError("That is not a single, plain email address.", shown)
    try:
        normalize_alias_address(text)  # the server's one judge of a plain mailbox
        local, domain = split_address(text)
        a_label = domain_a_label(domain)
    except ValueError:
        raise RuleProblemError("That is not a valid email address.", shown) from None
    if a_label.rsplit(".", 1)[-1].isdigit():  # an IP address (192.0.2.1) or a number, never a name
        raise RuleProblemError("An address at an IP address or a number is not allowed.", shown)
    return f"{local}@{a_label}"


def owner_domain(mailbox: Mailbox) -> str:
    return split_address(mailbox.owner.primary_address)[1].lower()


def outside_allowed(session: Session, mailbox: Mailbox) -> bool:
    """Whether the mailbox's domain lets its rules forward to addresses this server does not host
    (the admin's per-domain switch; on when the domain has no row)."""
    row = session.scalar(select(MailDomain).where(MailDomain.name == owner_domain(mailbox)))
    return True if row is None else bool(row.allow_outside_forwarding)


def is_local(session: Session, address: str) -> bool:
    """Whether ``address`` is a user or alias of this server (not merely at a domain it hosts: a
    mailbox that does not exist is mail that leaves, bounces, or lands in a catch-all)."""
    try:
        return user_by_address(session, address) is not None
    except ValueError:
        return False


def is_own_address(session: Session, mailbox: Mailbox, address: str) -> bool:
    user = user_by_address(session, address)
    return user is not None and user.id == mailbox.owner_user_id


def check_destinations(
    session: Session,
    mailbox: Mailbox,
    kind: str,
    addresses: Iterable[object],
    *,
    existing: Collection[str] = (),
) -> list[str]:
    """The normalized, de-duplicated destinations of one forward/redirect action, or
    :class:`RuleProblemError` for the first that may not be used (``kind`` names the action).
    ``existing`` are the (lower-case) destinations the rule being rewritten already names: a
    rule written before a limit existed that is sent again unchanged is not refused for what it
    already did (it cannot send to anyone new)."""
    result: dict[str, str] = {}
    allowed = outside_allowed(session, mailbox)
    for raw in addresses:
        address = normalize_destination(raw)
        if address.lower() in existing:
            result.setdefault(address.lower(), address)
            continue
        if is_own_address(session, mailbox, address):
            raise RuleProblemError("You cannot send a rule's mail to your own address.", address)
        if not allowed and not is_local(session, address):
            raise RuleProblemError(
                "Your administrator does not allow forwarding to addresses outside this server.",
                address,
            )
        result.setdefault(address.lower(), address)
    if not result:
        raise RuleProblemError(f"The {kind} action names no address.")
    return list(result.values())


def rule_destinations(actions: Sequence[Any]) -> set[str]:
    """The distinct (case-folded) destinations a stored action list names."""
    found: set[str] = set()
    for action in actions:
        if not isinstance(action, Mapping):
            continue
        for key in DESTINATION_KEYS:
            value = action.get(key)
            if isinstance(value, list):
                found.update(str(item).strip().lower() for item in value)
    return found


def check_rule_cap(actions: Sequence[Any], *, before: Collection[str] = ()) -> None:
    """Refuse a rule that names more than :data:`MAX_DESTINATIONS_PER_RULE` addresses, unless it
    names no one that the rule (``before``) did not already name: a rule written before the cap
    existed may be sent again, turned off or cut down, never grown."""
    after = rule_destinations(actions)
    if len(after) > MAX_DESTINATIONS_PER_RULE and not after <= set(before):
        raise RuleProblemError(
            f"One rule may send to at most {MAX_DESTINATIONS_PER_RULE} addresses.",
        )


def destination_pairs(session: Session, mailbox: Mailbox) -> frozenset[tuple[str, str]]:
    """``(rule id, destination)`` for every destination the mailbox's rules name (a rule's own
    count is its distinct destinations; the mailbox's is all of them together)."""
    found: set[tuple[str, str]] = set()
    for rule in session.scalars(select(InboxRule).where(InboxRule.mailbox_id == mailbox.id)):
        try:
            actions = json.loads(rule.actions_json or "[]")
        except ValueError:
            continue
        for address in rule_destinations(actions if isinstance(actions, list) else []):
            found.add((rule.rule_id, address))
    return frozenset(found)


def mailbox_destination_count(session: Session, mailbox: Mailbox) -> int:
    """How many destinations the mailbox's rules name, all together (each rule counted whole)."""
    return len(destination_pairs(session, mailbox))


def check_mailbox_cap(
    session: Session,
    mailbox: Mailbox,
    before: frozenset[tuple[str, str]] | None = None,
) -> None:
    """Refuse a set of rules that names more than :data:`MAX_DESTINATIONS_PER_MAILBOX` addresses.
    Call it after the rows are flushed. ``before`` is :func:`destination_pairs` from before the
    change: a mailbox that is over the cap from before the cap existed can still delete and turn
    off rules and change anything that sends to no one new; only a change that adds a destination
    (a new rule, a new address) is refused."""
    session.flush()
    after = destination_pairs(session, mailbox)
    if len(after) <= MAX_DESTINATIONS_PER_MAILBOX:
        return
    if before is not None and after <= before:
        return
    raise RuleProblemError(
        f"Your rules may send to at most {MAX_DESTINATIONS_PER_MAILBOX} addresses in all."
    )


# --------------------------------------------------------------------------- delivery time


def _in_junk(session: Session, mailbox: Mailbox, item: Item) -> bool:
    junk = folder_by_role(session, mailbox.id, SpecialFolder.JUNK)
    return junk is not None and item.folder_id == junk.id


def _stamped_spam(raw_mime: bytes) -> bool:
    status = parse_headers(header_section(raw_mime), COMPAT32_POLICY).get("X-Spam-Status")
    return status is not None and status.strip().lower().startswith("yes")


def is_spam(session: Session, mailbox: Mailbox, item: Item) -> bool:
    """Whether ``item`` is in Junk now or carries our filter's ``X-Spam-Status: Yes``."""
    return _in_junk(session, mailbox, item) or _stamped_spam(item.mime_blob or b"")


def _is_local(session: Session, address: str, known: dict[str, bool]) -> bool:
    if address not in known:
        known[address] = user_by_address(session, address) is not None
    return known[address]


def sent_this_hour(session: Session, mailbox: Mailbox, now: datetime | None = None) -> int:
    """Outside recipients (addresses that are not a user or alias of this server) of the rule
    messages the mailbox has queued in the last hour. Mail between the server's own users sends
    nothing out, so it does not count."""
    since = (now or datetime.now(UTC)) - HOUR
    total = 0
    known: dict[str, bool] = {}
    for spec in session.scalars(
        select(OutboundMessage.compose_spec).where(
            OutboundMessage.mailbox_id == mailbox.id,
            OutboundMessage.compose_spec.is_not(None),
            OutboundMessage.created_at >= since,
        )
    ):
        try:
            data = json.loads(spec or "{}")
        except ValueError:
            continue
        if isinstance(data, dict) and data.get("action") in SENDING_KEYS:
            recipients = data.get("recipients")
            if isinstance(recipients, list):
                total += sum(1 for r in recipients if not _is_local(session, str(r), known))
            else:
                total += 1
    return total


_capped: dict[int, int] = {}


def _tell_capped_once(session: Session, mailbox: Mailbox) -> None:
    """Log, and tell the owner in their Inbox, that the mailbox reached its hourly cap (once per
    mailbox per hour: the sends that follow are dropped quietly)."""
    hour = int(time.time() // 3600)
    if _capped.get(mailbox.id) == hour:
        return
    if len(_capped) > 10_000:
        _capped.clear()
    _capped[mailbox.id] = hour
    logger.warning(
        "mailbox %s reached its hourly cap of %d rule sends; further sends are skipped until the "
        "hour has passed",
        mailbox.id,
        HOURLY_SEND_CAP,
    )
    from ..adminops import notices  # (lazy: it imports the delivery)

    notices.sending_cap_reached(session, mailbox.owner, HOURLY_SEND_CAP)


def permitted_recipients(
    session: Session,
    mailbox: Mailbox,
    item: Item,
    recipients: list[str],
    *,
    names_destinations: bool,
) -> list[str]:
    """The recipients a matched rule may really send to now: none when the message is spam or in
    Junk or the hourly cap would be passed; for a forward or redirect (``names_destinations``) only
    the users and aliases of this server when the mailbox's domain forbids outside forwarding."""
    if not recipients:
        return []
    if is_spam(session, mailbox, item):
        logger.info("rule send skipped for mailbox %s: the message is spam", mailbox.id)
        return []
    if names_destinations and not outside_allowed(session, mailbox):
        kept = [address for address in recipients if is_local(session, address)]
        if len(kept) != len(recipients):
            logger.info(
                "rule send to %d outside address(es) skipped for mailbox %s: the domain does not "
                "allow forwarding outside",
                len(recipients) - len(kept),
                mailbox.id,
            )
        recipients = kept
        if not recipients:
            return []
    known: dict[str, bool] = {}
    local = [address for address in recipients if _is_local(session, address, known)]
    outside = len(recipients) - len(local)
    if outside and sent_this_hour(session, mailbox) + outside > HOURLY_SEND_CAP:
        _tell_capped_once(session, mailbox)
        return local  # (mail to the server's own users sends nothing out and is not capped)
    return recipients
