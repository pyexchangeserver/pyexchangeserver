"""The inbox-rules editor's model: one :class:`RuleSpec` over the rows EWS also manages.

The webmail form builds a :class:`RuleSpec`; :func:`save_rule` validates it and lowers it into an
:class:`~pyexchangeserver.store.InboxRule` row through the SAME functions the EWS write path
(``ews/operations/updateinboxrules.py``) uses -- the AQS predicate, the verbatim ``t:Conditions``
XML and the ordered action list -- so a rule made here reads back through ``GetInboxRules`` as the
client would have written it, and the other way round. :func:`spec_of` reads a row back into a
spec, but returns one **only when lowering that spec reproduces the stored row exactly**: a rule
made in Outlook with a condition, exception or action combination the editor cannot show is not
editable here (it can still be turned off, reordered and deleted), so the editor can never
silently narrow or widen a rule it does not understand.

The sending safeguards (``rules/safeguards.py``) are applied here as in EWS; the re-authentication
the webmail asks for a rule that sends is the route's (it needs the request).
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass, replace
from typing import Any
from uuid import uuid4
from xml.etree.ElementTree import Element, SubElement, fromstring

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..store import Folder, InboxRule, Item, Mailbox, SpecialFolder
from . import safeguards
from .lowering import (
    NS_M,
    NS_T,
    PREDICATE_ORDER,
    in_sequence_order,
    predicate_query,
    verbatim_xml,
)
from .safeguards import RuleProblemError

NAME_MAX = 100
VALUES_MAX = 10
VALUE_MAX = 200
CATEGORIES_MAX = 10
CATEGORY_MAX = 60
RULES_MAX = 100
_BAD_VALUE = ('"', "“", "”")

#: (spec field, EWS RulePredicate name, label of the form)
CONDITIONS = (
    ("body", "ContainsBodyStrings", "Body contains"),
    ("subject", "ContainsSubjectStrings", "Subject contains"),
    ("from_", "FromAddresses", "From contains"),
    ("sent_to", "SentToAddresses", "Sent to (To) contains"),
)


@dataclass(frozen=True, slots=True)
class RuleSpec:
    name: str = ""
    enabled: bool = True
    match_all: bool = False
    from_: tuple[str, ...] = ()
    subject: tuple[str, ...] = ()
    body: tuple[str, ...] = ()
    sent_to: tuple[str, ...] = ()
    mark_read: bool = False
    categories: tuple[str, ...] = ()
    move_fid: int | None = None
    copy_fid: int | None = None
    delete: bool = False
    forward: tuple[str, ...] = ()
    forward_attachment: tuple[str, ...] = ()
    redirect: tuple[str, ...] = ()
    #: The EWS item id of the reply template (one of the user's drafts), "" for none.
    reply_template: str = ""
    stop: bool = False

    @property
    def sends(self) -> bool:
        return bool(self.forward or self.forward_attachment or self.redirect or self.reply_template)


def _element(spec: RuleSpec) -> Element | None:
    """The ``t:Conditions`` element of the spec (None for match-all), as the wire would carry it."""
    conditions = Element(f"{{{NS_T}}}Conditions")
    for attr, name, _label in CONDITIONS:
        values = getattr(spec, attr)
        if not values:
            continue
        predicate = SubElement(conditions, f"{{{NS_T}}}{name}")
        for value in values:
            if name in ("FromAddresses", "SentToAddresses"):
                address = SubElement(predicate, f"{{{NS_T}}}Address")
                SubElement(address, f"{{{NS_T}}}EmailAddress").text = value
            else:
                SubElement(predicate, f"{{{NS_T}}}String").text = value
    return conditions if len(conditions) else None


def lower_conditions(spec: RuleSpec) -> dict[str, str]:
    """The ``conditions_json`` envelope of the spec, as the EWS write path would make it."""
    conditions = _element(spec)
    return {
        "predicate": predicate_query(conditions),
        "conditions_xml": verbatim_xml(in_sequence_order(conditions, PREDICATE_ORDER)),
        "exceptions_xml": "",
    }


def lower_actions(spec: RuleSpec) -> list[dict[str, object]]:
    actions: list[dict[str, object]] = []
    if spec.mark_read:
        actions.append({"markRead": True})
    if spec.categories:
        actions.append({"categorize": list(spec.categories)})
    if spec.copy_fid is not None:
        actions.append({"copy": spec.copy_fid})
    if spec.move_fid is not None:
        actions.append({"move": spec.move_fid})
    if spec.delete:
        actions.append({"delete": True})
    if spec.forward:
        actions.append({"forward": list(spec.forward)})
    if spec.forward_attachment:
        actions.append({"forwardAsAttachment": list(spec.forward_attachment)})
    if spec.redirect:
        actions.append({"redirect": list(spec.redirect)})
    if spec.reply_template:
        actions.append({"replyWithMessage": spec.reply_template})
    if spec.stop:
        actions.append({"stop": True})
    return actions


# --------------------------------------------------------------------------- reading a row


def _canonical(actions: Sequence[object]) -> str:
    """An action list as a comparable text: order and the order of addresses do not matter."""
    keyed = []
    for action in actions:
        if isinstance(action, dict):
            keyed.append(json.dumps(action, sort_keys=True))
    return "\n".join(sorted(keyed))


def spec_of(rule: InboxRule) -> RuleSpec | None:
    """The row as a spec, or None when the editor cannot reproduce it exactly (see the module
    docstring)."""
    try:
        envelope = json.loads(rule.conditions_json or "{}")
        actions = json.loads(rule.actions_json or "[]")
    except ValueError:
        return None
    if not isinstance(envelope, dict) or not isinstance(actions, list):
        return None
    if envelope.get("exceptions_xml"):
        return None
    values: dict[str, Any] = {}
    xml = str(envelope.get("conditions_xml") or "")
    if xml:
        try:
            root = fromstring(f'<r xmlns:t="{NS_T}" xmlns:m="{NS_M}">{xml}</r>')
        except Exception:
            return None
        node = next(iter(root), None)
        if node is None:
            return None
        by_name = {name: attr for attr, name, _label in CONDITIONS}
        for predicate in node:
            local = predicate.tag.rpartition("}")[2]
            attr = by_name.get(local)
            if attr is None or attr in values:
                return None
            texts: list[str] = []
            for child in predicate:
                if local in ("FromAddresses", "SentToAddresses"):
                    email = next(iter(child), None)
                    texts.append((email.text or "") if email is not None else "")
                else:
                    texts.append(child.text or "")
            values[attr] = tuple(texts)
    spec = RuleSpec(
        name=rule.display_name,
        enabled=bool(rule.is_enabled),
        match_all=not xml,
        **values,
    )
    parts: dict[str, Any] = {}
    for action in actions:
        if not isinstance(action, dict) or len(action) != 1:
            return None
        ((key, value),) = action.items()
        if key in parts:
            return None
        parts[key] = value
    try:
        spec = _with_actions(spec, parts)
    except (TypeError, ValueError):
        return None
    # The proof that nothing is lost: lowering the spec gives back the stored row.
    lowered = lower_conditions(spec)
    stored = str(envelope.get("predicate", ""))
    if _groups(lowered["predicate"]) != _groups(stored) or lowered["conditions_xml"] != xml:
        return None
    if _canonical(lower_actions(spec)) != _canonical(actions) or spec.stop != bool(rule.is_stop):
        return None
    return spec


def _groups(predicate: str) -> list[str]:
    """The AND-ed groups of a predicate string, sorted: a client may send its conditions in any
    order (the verbatim XML is put in schema order, the predicate is not), and the order of
    conditions that are all required changes nothing."""
    groups: list[str] = []
    depth, quoted, start = 0, False, 0
    for index, char in enumerate(predicate + " "):
        if char == '"':
            quoted = not quoted
        elif not quoted and char == "(":
            depth += 1
        elif not quoted and char == ")":
            depth -= 1
        elif not quoted and depth == 0 and char == " ":
            if index > start:
                groups.append(predicate[start:index])
            start = index + 1
    return sorted(groups)


def _with_actions(spec: RuleSpec, parts: dict[str, Any]) -> RuleSpec:
    def addresses(key: str) -> tuple[str, ...]:
        value = parts.get(key, [])
        if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
            raise TypeError(key)
        return tuple(value)

    known = {
        "markRead",
        "categorize",
        "copy",
        "move",
        "delete",
        "forward",
        "forwardAsAttachment",
        "redirect",
        "replyWithMessage",
        "stop",
    }
    if set(parts) - known:
        raise ValueError("an action the editor does not know")
    return replace(
        spec,
        mark_read=parts.get("markRead") is True,
        categories=addresses("categorize"),
        copy_fid=int(parts["copy"]) if "copy" in parts else None,
        move_fid=int(parts["move"]) if "move" in parts else None,
        delete=parts.get("delete") is True,
        forward=addresses("forward"),
        forward_attachment=addresses("forwardAsAttachment"),
        redirect=addresses("redirect"),
        reply_template=str(parts.get("replyWithMessage", "")),
        stop=parts.get("stop") is True,
    )


# --------------------------------------------------------------------------- the user's things


def own_mail_folders(session: Session, mailbox: Mailbox) -> list[tuple[int, str]]:
    """``(fid, name)`` of the mail folders a rule may file into: this mailbox's only."""
    rows = session.scalars(
        select(Folder)
        .where(Folder.mailbox_id == mailbox.id, Folder.folder_class.like("IPF.Note%"))
        .order_by(Folder.display_name)
    )
    hidden = {SpecialFolder.ROOT.value, SpecialFolder.MAILBOX_ROOT.value}
    return [(row.fid, row.display_name) for row in rows if row.special_role not in hidden]


def own_drafts(session: Session, mailbox: Mailbox) -> list[tuple[str, str]]:
    """``(EWS item id, subject)`` of the user's drafts, the candidates for a reply template."""
    from ..store.service import folder_by_role
    from .engine import template_ref

    drafts = folder_by_role(session, mailbox.id, SpecialFolder.DRAFTS)
    if drafts is None:
        return []
    rows = session.execute(
        select(Item.mid, Item.subject)
        .where(
            Item.mailbox_id == mailbox.id,
            Item.folder_id == drafts.id,
            Item.message_class == "IPM.Note",
        )
        .order_by(Item.mid.desc())
        .limit(200)
    )
    return [(template_ref(mailbox.id, mid), subject or "(no subject)") for mid, subject in rows]


# --------------------------------------------------------------------------- reply templates

#: The class of the hidden copy of a draft that a rule answers with (as Exchange keeps a reply
#: template: an associated message of the mailbox, not a message anyone reads).
TEMPLATE_CLASS = "IPM.Note.Rules.ReplyTemplate.Microsoft"


def _stored_actions(rule: InboxRule | None) -> list[object]:
    if rule is None:
        return []
    try:
        actions = json.loads(rule.actions_json or "[]")
    except ValueError:
        return []
    return actions if isinstance(actions, list) else []


def template_of(rule: InboxRule) -> str:
    """The reply template reference stored in ``rule``'s actions, ``""`` for none."""
    try:
        actions = json.loads(rule.actions_json or "[]")
    except ValueError:
        return ""
    for action in actions if isinstance(actions, list) else []:
        if isinstance(action, dict) and isinstance(action.get("replyWithMessage"), str):
            return str(action["replyWithMessage"])
    return ""


def snapshot_template(
    session: Session, mailbox: Mailbox, spec: RuleSpec, *, current: str
) -> RuleSpec:
    """``spec`` with its reply template made a private copy: a draft chosen now is copied into a
    hidden template of the mailbox and the rule names the copy, so that editing or deleting the
    draft later changes nothing the rule sends. The rule's own saved copy (``current``) is kept
    as it is."""
    from ..store.service import create_item, folder_by_role
    from .engine import template_item, template_ref

    if not spec.reply_template or spec.reply_template == current:
        return spec
    source = template_item(session, mailbox, spec.reply_template)
    inbox = folder_by_role(session, mailbox.id, SpecialFolder.INBOX)
    if source is None or inbox is None:
        raise RuleProblemError("The reply template must be one of your drafts.")
    copy = create_item(
        session,
        folder=inbox,
        message_class=TEMPLATE_CLASS,
        subject=source.subject or "",
        is_associated=True,
        is_read=True,
        size=len(source.body or ""),
        native_body_type=source.native_body_type,
        body=source.body,
        body_preview=source.body_preview,
    )
    return replace(spec, reply_template=template_ref(mailbox.id, copy.mid))


def drop_template(session: Session, mailbox: Mailbox, reference: str) -> None:
    """Delete the hidden copy ``reference`` names, if it is one this editor made (never a draft or
    an item an email program named)."""
    from ..store.service import delete_item
    from .engine import template_item

    if not reference:
        return
    item = template_item(session, mailbox, reference)
    if item is not None and item.is_associated and item.message_class == TEMPLATE_CLASS:
        delete_item(session, item)


def drop_template_if_replaced(
    session: Session, mailbox: Mailbox, old: str, rule: InboxRule
) -> None:
    """After a save: the copy the rule used to name goes when the rule names another."""
    if old and old != template_of(rule):
        drop_template(session, mailbox, old)


# --------------------------------------------------------------------------- validating


def _clean_values(raw: tuple[str, ...], label: str, problems: list[str]) -> tuple[str, ...]:
    seen: dict[str, str] = {}
    for value in raw:
        text = value.strip()
        if not text:
            continue
        if len(text) > VALUE_MAX:
            problems.append(f"{label}: a value is longer than {VALUE_MAX} characters.")
            continue
        if any(ch in text for ch in _BAD_VALUE) or any(
            ord(ch) < 32 or ord(ch) == 127 for ch in text
        ):
            problems.append(f"{label}: quotes and control characters cannot be used.")
            continue
        seen.setdefault(text.lower(), text)
    if len(seen) > VALUES_MAX:
        problems.append(f"{label}: at most {VALUES_MAX} values.")
    return tuple(seen.values())[:VALUES_MAX]


def validate(
    session: Session,
    mailbox: Mailbox,
    spec: RuleSpec,
    *,
    redirect_ok: bool,
    current: InboxRule | None = None,
) -> tuple[RuleSpec, list[str]]:
    """The spec cleaned (values trimmed and de-duplicated, destinations normalized) and the reasons
    it cannot be saved; no reasons means it can. ``redirect_ok``: SRS is configured (EWS admits a
    redirect only then, and so does the editor). ``current`` is the rule being edited: its own
    saved template stays a valid choice (it is not one of the drafts)."""
    problems: list[str] = []
    name = " ".join(spec.name.split())
    if not name:
        problems.append("Give the rule a name.")
    if len(name) > NAME_MAX:
        problems.append(f"The name is longer than {NAME_MAX} characters.")
        name = name[:NAME_MAX]
    cleaned: dict[str, tuple[str, ...]] = {}
    for attr, _name, label in CONDITIONS:
        cleaned[attr] = _clean_values(getattr(spec, attr), label, problems)
    any_condition = any(cleaned.values())
    if spec.match_all and any_condition:
        problems.append("Choose either all messages or the conditions, not both.")
    if not spec.match_all and not any_condition:
        problems.append("Add a condition, or choose all messages.")
    categories = tuple(dict.fromkeys(c.strip() for c in spec.categories if c.strip()).keys())
    if len(categories) > CATEGORIES_MAX or any(len(c) > CATEGORY_MAX for c in categories):
        problems.append(f"At most {CATEGORIES_MAX} categories of {CATEGORY_MAX} characters.")
        categories = tuple(c[:CATEGORY_MAX] for c in categories[:CATEGORIES_MAX])
    if any(ord(ch) < 32 for c in categories for ch in c) or any(
        ch in c for c in categories for ch in '",;'
    ):
        problems.append(
            "A category cannot contain quotes, commas, semicolons or control characters."
        )

    folders = {fid for fid, _name in own_mail_folders(session, mailbox)}
    for fid, label in ((spec.move_fid, "move"), (spec.copy_fid, "copy")):
        if fid is not None and fid not in folders:
            problems.append(f"The folder to {label} to is not one of your folders.")
    if spec.delete and spec.move_fid is not None:
        problems.append("Delete and move to a folder cannot be combined: choose one.")

    sends: dict[str, tuple[str, ...]] = {}
    stored = _stored_actions(current)
    existing = safeguards.rule_destinations(stored)
    for attr, kind in (
        ("forward", "forward"),
        ("forward_attachment", "forward as attachment"),
        ("redirect", "redirect"),
    ):
        typed = tuple(v for v in getattr(spec, attr) if v.strip())
        sends[attr] = ()
        if not typed:
            continue
        try:
            sends[attr] = tuple(
                safeguards.check_destinations(session, mailbox, kind, typed, existing=existing)
            )
        except RuleProblemError as problem:
            problems.append(f"{kind.capitalize()}: {problem.message} {problem.value}".rstrip())
    if spec.reply_template:
        valid = {item_id for item_id, _subject in own_drafts(session, mailbox)}
        if current is not None and (kept := template_of(current)):
            valid.add(kept)
        if spec.reply_template not in valid:
            problems.append("The reply template must be one of your drafts.")

    result = RuleSpec(
        name=name,
        enabled=spec.enabled,
        match_all=spec.match_all,
        from_=cleaned["from_"],
        subject=cleaned["subject"],
        body=cleaned["body"],
        sent_to=cleaned["sent_to"],
        mark_read=spec.mark_read,
        categories=categories,
        move_fid=spec.move_fid,
        copy_fid=spec.copy_fid,
        delete=spec.delete,
        forward=sends["forward"],
        forward_attachment=sends["forward_attachment"],
        redirect=sends["redirect"],
        reply_template=spec.reply_template,
        stop=spec.stop,
    )
    if not lower_actions(result):
        problems.append("Choose at least one action.")
    if result.redirect and not redirect_ok:
        problems.append("Redirecting mail is not available on this server.")
    try:
        safeguards.check_rule_cap(lower_actions(result), before=existing)
    except RuleProblemError as problem:
        problems.append(problem.message)
    if not spec.match_all and any_condition and not lower_conditions(result)["predicate"]:
        problems.append("A condition has no usable text.")  # (never stored as match-all)
    return result, problems


# --------------------------------------------------------------------------- the rules


def rules_of(session: Session, mailbox: Mailbox) -> list[InboxRule]:
    return list(
        session.scalars(
            select(InboxRule)
            .where(InboxRule.mailbox_id == mailbox.id)
            .order_by(InboxRule.priority, InboxRule.id)
        )
    )


def rule_by_id(session: Session, mailbox: Mailbox, rule_id: str) -> InboxRule | None:
    if not rule_id or len(rule_id) > 64:
        return None
    return session.scalar(
        select(InboxRule).where(InboxRule.mailbox_id == mailbox.id, InboxRule.rule_id == rule_id)
    )


def apply_spec(rule: InboxRule, spec: RuleSpec) -> None:
    rule.display_name = spec.name
    rule.is_enabled = spec.enabled
    if spec.enabled:
        rule.awaiting_confirmation = False  # (turning it on is the owner's confirmation)
    rule.conditions_json = json.dumps(lower_conditions(spec))
    rule.actions_json = json.dumps(lower_actions(spec))
    rule.is_stop = spec.stop


def create_rule(session: Session, mailbox: Mailbox, spec: RuleSpec) -> InboxRule:
    rule = InboxRule(mailbox_id=mailbox.id, rule_id=uuid4().hex)
    top = session.scalar(
        select(func.max(InboxRule.priority)).where(InboxRule.mailbox_id == mailbox.id)
    )
    rule.priority = (top or 0) + 1
    apply_spec(rule, spec)
    session.add(rule)
    session.flush()
    return rule


def renumber(session: Session, mailbox: Mailbox, order: list[InboxRule]) -> None:
    """Priorities 1..n in ``order`` (EWS's Priority is the same column)."""
    for index, rule in enumerate(order, start=1):
        rule.priority = index
    session.flush()


def move(session: Session, mailbox: Mailbox, rule: InboxRule, offset: int) -> None:
    order = rules_of(session, mailbox)
    index = next(i for i, row in enumerate(order) if row.id == rule.id)
    target = index + offset
    if 0 <= target < len(order):
        order[index], order[target] = order[target], order[index]
    renumber(session, mailbox, order)
