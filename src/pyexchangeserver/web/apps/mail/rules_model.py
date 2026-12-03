"""Mail settings, Rules: the store functions behind the editor (each runs in one ``DbWork`` call).

WRITE TABLE (what the page stores, and what stores the same):

=========================  ===========================================  ============================
What                       Stored as                                    Same as
=========================  ===========================================  ============================
Create / edit a rule       an ``InboxRule`` row: ``conditions_json``    EWS UpdateInboxRules
                           (AQS predicate + verbatim ``t:Conditions``)  Create/SetRuleOperation
                           and ``actions_json``, made by the SAME
                           lowering functions (``rules/editor.py``)
Turn on / off, delete      ``is_enabled`` / the row                     EWS Set/DeleteRuleOperation
Move up / down             ``priority`` renumbered 1..n                 EWS ``t:Priority``
=========================  ===========================================  ============================

A change that adds, changes or turns on a rule that sends mail (forward, forward as attachment,
redirect, reply), or that lets more messages reach one that is on (its conditions or stop flag, a
rule above it that stopped the rules, moving it up), only stands with ``authed=True``: the route
has then checked the password (and the two-step code) in the same request. Every writer decides
that itself (:func:`_guarded`: it makes the change, compares the sending rules before and after,
and undoes it when it widens them and the caller is not ``authed``), so a route that forgot cannot
write one. A change that does stand also writes the notice mail (``rules/changes.py``), as the
EWS path does.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field

from sqlalchemy.orm import Session

from ....rules import changes, editor, safeguards
from ....rules.editor import RuleSpec
from ....store import InboxRule, Mailbox

MAX_RULES = editor.RULES_MAX


@dataclass(frozen=True, slots=True)
class RuleRow:
    rule_id: str
    name: str
    enabled: bool
    editable: bool
    sends: bool
    #: Written over EWS for an account with two-step and stored off until confirmed here.
    awaiting: bool
    summary: tuple[str, ...]
    first: bool
    last: bool


@dataclass(frozen=True, slots=True)
class FormData:
    spec: RuleSpec
    folders: tuple[tuple[int, str], ...]
    drafts: tuple[tuple[str, str], ...]
    rule_id: str | None = None
    #: The Outlook categories the stored rule carries (read-only here: the form cannot add any, only
    #: keep them or, with ``drop_categories``, remove them).
    categories: tuple[str, ...] = ()
    drop_categories: bool = False


def _mailbox(session: Session, mailbox_id: int) -> Mailbox:
    mailbox = session.get(Mailbox, mailbox_id)
    assert mailbox is not None
    return mailbox


def _folder_names(session: Session, mailbox: Mailbox) -> dict[int, str]:
    return dict(editor.own_mail_folders(session, mailbox))


def summarize(spec: RuleSpec, folders: dict[int, str]) -> tuple[str, ...]:
    lines: list[str] = []
    if spec.match_all:
        lines.append("When: any message arrives")
    for attr, _name, label in editor.CONDITIONS:
        values = getattr(spec, attr)
        if values:
            lines.append(f"When: {label.lower()} {' or '.join(values)}")
    if spec.mark_read:
        lines.append("Mark as read")
    if spec.categories:
        lines.append(f"Categorize as {', '.join(spec.categories)}")
    if spec.copy_fid is not None:
        lines.append(f"Copy to {folders.get(spec.copy_fid, 'a folder')}")
    if spec.move_fid is not None:
        lines.append(f"Move to {folders.get(spec.move_fid, 'a folder')}")
    if spec.delete:
        lines.append("Delete (to Deleted Items)")
    if spec.forward:
        lines.append(f"Forward to {', '.join(spec.forward)}")
    if spec.forward_attachment:
        lines.append(f"Forward as an attachment to {', '.join(spec.forward_attachment)}")
    if spec.redirect:
        lines.append(f"Redirect to {', '.join(spec.redirect)}")
    if spec.reply_template:
        lines.append("Reply with a template")
    if spec.stop:
        lines.append("Stop processing more rules")
    return tuple(lines)


def load_list(session: Session, mailbox_id: int) -> list[RuleRow]:
    mailbox = _mailbox(session, mailbox_id)
    folders = _folder_names(session, mailbox)
    rules = editor.rules_of(session, mailbox)
    rows: list[RuleRow] = []
    for index, rule in enumerate(rules):
        spec = editor.spec_of(rule)
        sends = bool(changes.sending_actions(rule.actions_json))
        rows.append(
            RuleRow(
                rule_id=rule.rule_id,
                name=rule.display_name or "(no name)",
                enabled=bool(rule.is_enabled),
                editable=spec is not None,
                sends=sends,
                awaiting=bool(rule.awaiting_confirmation),
                summary=summarize(spec, folders)
                if spec is not None
                else ("Made in another mail program: edit it there.",),
                first=index == 0,
                last=index == len(rules) - 1,
            )
        )
    return rows


def load_form(session: Session, mailbox_id: int, rule_id: str | None) -> FormData | None:
    """The form for a new rule (``rule_id`` None) or an existing one; None when the rule is not
    found or the editor cannot reproduce it."""
    mailbox = _mailbox(session, mailbox_id)
    spec = RuleSpec(name="", match_all=False)
    if rule_id is not None:
        rule = editor.rule_by_id(session, mailbox, rule_id)
        found = editor.spec_of(rule) if rule is not None else None
        if found is None:
            return None
        spec = found
    return FormData(
        spec,
        tuple(editor.own_mail_folders(session, mailbox)),
        tuple(editor.own_drafts(session, mailbox)),
        rule_id,
        categories=spec.categories,
    )


def _destinations(spec: RuleSpec) -> set[tuple[str, str]]:
    """``(kind, address)`` for every destination the spec names."""
    return {
        (kind, address.lower())
        for kind, addresses in (
            ("forward", spec.forward),
            ("forwardAsAttachment", spec.forward_attachment),
            ("redirect", spec.redirect),
        )
        for address in addresses
    }


@dataclass(slots=True)
class SaveResult:
    errors: list[str] = field(default_factory=list)
    rule_id: str | None = None
    #: The row is missing (deleted elsewhere, or not this mailbox's).
    missing: bool = False
    #: The change needs the password (and code): nothing was written. The route asks and calls
    #: again with ``authed=True``.
    reauth: bool = False


def _guarded(
    session: Session,
    mailbox: Mailbox,
    change: Callable[[], None],
    *,
    authed: bool,
    client: str,
) -> bool:
    """Run ``change`` (it writes rules) and say whether it stands. A change that adds, changes or
    turns on a rule that sends mail, or lets more messages reach one that is on (its conditions,
    its stop flag, or a rule above it that stopped the rules and no longer does), needs the
    password in this request (``authed``): without it the change is undone (``False``) and nothing
    is written. With it the owner is told, as for every such change."""
    before = changes.snapshot(session, mailbox)
    pairs = safeguards.destination_pairs(session, mailbox)
    savepoint = session.begin_nested()
    try:
        change()
        widened = bool(changes.added_or_changed(before, changes.snapshot(session, mailbox)))
        if widened and not authed:
            savepoint.rollback()
            return False
        safeguards.check_mailbox_cap(session, mailbox, pairs)
    except safeguards.RuleProblemError:
        savepoint.rollback()
        raise
    savepoint.commit()
    changes.notify(session, mailbox, before, source="webmail", client=client)
    return True


def save_rule(
    session: Session,
    mailbox_id: int,
    rule_id: str | None,
    spec: RuleSpec,
    *,
    authed: bool,
    redirect_ok: bool,
    client: str,
) -> SaveResult:
    mailbox = _mailbox(session, mailbox_id)
    rule: InboxRule | None = None
    before_spec: RuleSpec | None = None
    if rule_id is not None:
        rule = editor.rule_by_id(session, mailbox, rule_id)
        before_spec = editor.spec_of(rule) if rule is not None else None
        if rule is None or before_spec is None:
            return SaveResult(missing=True)
    cleaned, problems = editor.validate(
        session, mailbox, spec, redirect_ok=redirect_ok, current=rule
    )
    if rule is None and len(editor.rules_of(session, mailbox)) >= MAX_RULES:
        problems.append(f"You can have at most {MAX_RULES} rules.")
    if problems:
        return SaveResult(errors=problems)
    # A new or changed destination is an address mail may be sent to: the password (and code) is
    # asked whether the rule is on or off (a rule that is off is one click from on, and the
    # one-click turn-on is no check of what it names).
    if not authed and _destinations(cleaned) - (
        _destinations(before_spec) if before_spec is not None else set()
    ):
        return SaveResult(reauth=True)
    saved: list[InboxRule] = []
    old_template = before_spec.reply_template if before_spec is not None else ""

    def change() -> None:
        target = rule
        final = editor.snapshot_template(session, mailbox, cleaned, current=old_template)
        if target is None:
            target = editor.create_rule(session, mailbox, final)
        else:
            editor.apply_spec(target, final)
        saved.append(target)

    try:
        stood = _guarded(session, mailbox, change, authed=authed, client=client)
    except safeguards.RuleProblemError as problem:
        return SaveResult(errors=[problem.message])
    if not stood:
        return SaveResult(reauth=True)
    editor.drop_template_if_replaced(session, mailbox, old_template, saved[0])
    return SaveResult(rule_id=saved[0].rule_id)


def set_enabled(
    session: Session,
    mailbox_id: int,
    rule_id: str,
    enabled: bool,
    *,
    client: str,
    authed: bool = False,
) -> str:
    """``"ok"``, ``"missing"``, or ``"reauth"``: turning ON a rule that sends (or one whose actions
    the editor cannot read, which may send) is refused here; it goes through the edit form, which
    asks for the password. Turning a rule OFF is free, unless it stops the rules after it and a
    rule that sends and is on comes after it (then it needs the password: that rule would receive
    more)."""
    mailbox = _mailbox(session, mailbox_id)
    rule = editor.rule_by_id(session, mailbox, rule_id)
    if rule is None:
        return "missing"
    if enabled and not rule.is_enabled and changes.sending_actions(rule.actions_json):
        return "reauth"

    def change() -> None:
        rule.is_enabled = enabled

    return "ok" if _guarded(session, mailbox, change, authed=authed, client=client) else "reauth"


def delete_rule(
    session: Session, mailbox_id: int, rule_id: str, *, client: str, authed: bool = False
) -> str:
    """``"ok"``, ``"missing"`` or ``"reauth"`` (deleting a rule that stops the rules after it, above
    one that sends and is on, lets that one receive more)."""
    mailbox = _mailbox(session, mailbox_id)
    rule = editor.rule_by_id(session, mailbox, rule_id)
    if rule is None:
        return "missing"
    template = editor.template_of(rule)

    def change() -> None:
        assert rule is not None
        session.delete(rule)
        session.flush()
        editor.renumber(session, mailbox, editor.rules_of(session, mailbox))

    if not _guarded(session, mailbox, change, authed=authed, client=client):
        return "reauth"
    editor.drop_template(session, mailbox, template)
    return "ok"


def move_rule(
    session: Session,
    mailbox_id: int,
    rule_id: str,
    offset: int,
    *,
    client: str,
    authed: bool = False,
) -> str:
    """``"ok"``, ``"missing"`` or ``"reauth"`` (a move that puts a rule that sends above one that
    stops the rules lets that rule receive more)."""
    mailbox = _mailbox(session, mailbox_id)
    rule = editor.rule_by_id(session, mailbox, rule_id)
    if rule is None:
        return "missing"

    def change() -> None:
        assert rule is not None
        editor.move(session, mailbox, rule, offset)

    return "ok" if _guarded(session, mailbox, change, authed=authed, client=client) else "reauth"


def confirm_rule(session: Session, mailbox_id: int, rule_id: str, *, client: str) -> str:
    """Turn on a rule that was written over EWS and is awaiting the owner's confirmation:
    ``"ok"``, ``"missing"`` or ``"not-awaiting"``. The route has checked the password and the
    code in this request. It works for a rule the editor cannot show too (it changes nothing in
    it, only whether it is on), and tells the owner as any turning on of a sending rule does."""
    mailbox = _mailbox(session, mailbox_id)
    rule = editor.rule_by_id(session, mailbox, rule_id)
    if rule is None:
        return "missing"
    if not rule.awaiting_confirmation:
        return "not-awaiting"
    snapshot = changes.snapshot(session, mailbox)
    rule.is_enabled = True
    rule.awaiting_confirmation = False
    changes.notify(session, mailbox, snapshot, source="webmail", client=client)
    return "ok"
