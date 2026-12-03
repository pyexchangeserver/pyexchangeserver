"""UpdateInboxRules ([MS-OXWSRULES] §3.1.4.2) — the rules write path.

Parses the ``m:Operations`` batch (CreateRuleOperation / SetRuleOperation /
DeleteRuleOperation) against the mailbox's :class:`~pyexchangeserver.store.
InboxRule` rows. Create mints an opaque server-side ``rule_id``
(``uuid4().hex``); Set mutates the fields present on the incoming ``t:Rule``,
keyed by its ``t:RuleId`` (the RuleId itself is immutable); Delete removes the
row named by ``t:RuleId``. A Set/Delete naming an unknown RuleId is a validation
error (``RuleNotFound``).

**Errors ([MS-OXWSRULES] §3.1.4.2):** a rule operation that fails validation is NOT answered with
a code of its own (the first versions emitted ``ErrorInvalidRule`` / ``ErrorRuleNotFound``, which
are not in ``ResponseCodeType`` and which a .NET client cannot deserialize). The answer is
``ErrorInboxRulesValidationError`` with ``m:RuleOperationErrors``: one ``t:RuleOperationError`` per
failed operation (its ``OperationIndex`` in the request) holding the ``t:Error`` -- the
``FieldURI`` that failed, an ``ErrorCode`` from ``RuleValidationErrorCodeType`` (``RuleNotFound``,
``FolderDoesNotExist``, ``MissingParameter``, ``UnsupportedRule``, ``InvalidValue``), a message and
the offending ``FieldValue``. Every operation of the batch is validated, so all the failures come
back together.

**All-or-nothing ([MS-OXWSRULES] §3.1.4.2):** the whole batch runs inside ONE
``session.begin_nested()`` SAVEPOINT; ANY invalid operation rolls the entire
savepoint back, so zero rows persist on a mid-batch failure — a partial apply
would be a correctness bug.

**Action accept-list (the unimplemented-action enforcement — typed, never a
silent drop):** ``t:Actions`` children are validated against the explicit
accept-list :data:`_ACTION_ACCEPT_LIST` (move / copy / mark-read / categorize /
delete / stop-processing / forward / forward-as-attachment / reply-with-message
— every allowed action either stays local or resends FROM the mailbox owner,
so it is SPF/DKIM-aligned and needs no SRS). ``ForwardToRecipients`` and
``ForwardAsAttachmentToRecipients`` parse their recipient list into
``{"forward": [addr, ...]}`` / ``{"forwardAsAttachment": [addr, ...]}`` — the
delivery-time engine (:mod:`pyexchangeserver.rules.engine`) executes them
loop-safely. ``RedirectToRecipients`` preserves the original sender, so
it needs SRS to keep bounces SPF-aligned — it is deliberately NOT on the
static :data:`_ACTION_ACCEPT_LIST`; instead ``_parse_actions`` admits it ONLY
when ``ctx.config`` carries both ``srs_secret`` and ``srs_domain``, so "SRS
off" is a hard validation error (``UnsupportedRule`` on ``Action:RedirectToRecipients``), never
an accepted-then-inert row. It parses into ``{"redirect": [addr, ...]}``, same shape and same
empty-list rejection as forward. ``ServerReplyWithMessage`` (the
autoresponder-style bounce) IS on the static accept-list: it composes a
brand-new message FROM the mailbox owner (SPF/DKIM-aligned, like forward, no
SRS needed), so it needs no dynamic gate. It is a ``t:ItemIdType`` — an EMPTY
element carrying an ``Id`` attribute (the stored reply-template message), not
a recipient array or an inline body — parsed into
``{"replyWithMessage": <itemId>}``; a missing/empty ``Id`` is a typed
a validation error, same "could never fire" rejection as an empty forward
recipient list.
Because this is (effectively) an accept-list, an unimplemented action can
never be accepted-then-inert. A boolean action sent as ``false`` (e.g.
``<t:MarkAsRead>false</t:MarkAsRead>``) is an explicit no-op and is not
stored.

**Predicate lowering:** the supported ``t:Conditions`` RulePredicate children —
``ContainsSubjectStrings`` / ``ContainsBodyStrings`` / ``FromAddresses`` /
``SentToAddresses`` — are lowered into ONE AQS query **string** stored at
``conditions_json["predicate"]`` (terms AND-joined across predicate children;
multiple strings within one child are OR-grouped, matching [MS-OXORULE]
any-of-these semantics, e.g. ``subject:foo (body:a OR body:b)``). The stored
predicate is always a plain string — lambda-bearing ``aqs`` Node trees are
never serialized — and the engine recompiles it via
``aqs.parse_query_string`` → ``compile_predicate`` at delivery time. The
``t:Conditions``/``t:Exceptions`` sub-XML is ALSO captured verbatim into the
envelope's ``conditions_xml``/``exceptions_xml`` so GetInboxRules round-trips
byte-faithfully.

**Condition accept-then-widen guard (the same principle the action
accept-list states above, applied to conditions) — final split between the
two subsystems:** ``rules/engine.py``'s ``compile_rule_predicate`` treats an
EMPTY predicate string as MATCH-ALL — that is the correct, intentional
reading of a rule with no ``t:Conditions`` at all ([MS-OXWSRULES]: no
Conditions means unconditional). But it means an unimplemented condition can
never be accepted-then-ignored the way an unimplemented ACTION is refused
outright: ignoring a condition does not make the rule inert, it makes it
UNIVERSAL — a "delete when High Importance" rule whose only condition
(``t:Importance``) fails to lower becomes "delete EVERYTHING", which is far
more dangerous than the empty-actions case this module already guards.
``_apply_rule_element`` therefore rejects, with a validation error
(batch rollback, nothing persisted — same all-or-nothing posture as every
other typed reject in this module), when ``t:Conditions`` is present WITH at
least one child element, but ``rules.lowering.predicate_query`` lowered NONE of them
(the resulting predicate string is empty) — every RulePredicate child was
unsupported. Rejecting at admission is worth it HERE because it tells the
user immediately that the rule they wrote cannot be honoured at all, rather
than leaving them with a silently-inert rule discovered only later.

The discriminator is **"had children but lowered to nothing"**, not
**"predicate is empty"** — a rule with NO ``t:Conditions`` element at all, or
an EMPTY ``<t:Conditions/>``, is legitimately unconditional and MUST still be
accepted (a real, useful rule: "move everything to X"); ``len(conditions) >
0`` (element children, not text) is the guard that keeps that case out of the
reject path.

``t:Exceptions`` does NOT get this admission-time rejection, at any size —
this was deliberately reconsidered and is NOT an oversight. Once
``rules/engine.py``'s Layer 2 exists (a non-empty ``exceptions_xml`` compiles
to a NEVER-match predicate at evaluation time — see that module's docstring),
a stored rule with unevaluated exceptions is INERT, not over-broad: it simply
never fires, the same safe failure mode as any other defensively-skipped
action in this codebase. Inert is a nuisance a user will notice (their rule
"does nothing"); over-broad is what destroys or leaks mail without the user
ever knowing. Rejecting Exceptions at admission would buy nothing Layer 2
hasn't already bought, while it WOULD throw away something this module
otherwise guarantees everywhere else: "a stored rule carrying an unsupported
condition still round-trips verbatim through Get/Update" — exercised by
``test_updateinboxrules_create_then_get_round_trips`` in
``tests/rules/test_ews_inbox_rules.py``, which seeds a rule with a non-empty
``t:Exceptions`` and asserts it is accepted and echoed byte-faithfully by
GetInboxRules. That test asserts CORRECT, intended behaviour under this
design (not the bug this fix targets), and stays exactly as written.

**The partial-lowering case — deliberately NOT rejected either, decision
recorded here:** ``t:Conditions`` with SOME supported children and SOME
unsupported ones (e.g. ``ContainsSubjectStrings`` + ``HasAttachments``)
lowers only the supported children — the rule still narrows on subject, but
silently drops the attachments constraint, which widens the rule's actual
match set beyond what the user asked for. That is a DIFFERENT risk shape
than the two guarded above: it is not "accepted-then-universal" (Conditions)
or "accepted-then-inert" (Exceptions) — it is "accepted-then-firing-on-a-
superset-of-the-intended-messages", strictly narrower than match-all but
still broader than the user wrote. ``rules/engine.py``'s Layer 2 does NOT
neutralize this shape: a partially-lowered rule has a non-empty predicate
(the supported children DID lower to something), so it compiles and
evaluates normally — Layer 2's never-match guard only ever triggers on an
EMPTY predicate or a non-empty ``exceptions_xml``, neither of which describes
this case. This module does NOT reject the partial case at admission either,
because an existing, still-relied-on regression test
(``test_updateinboxrules_create_then_get_round_trips`` — the SAME test as
above) asserts exactly this shape is accepted: four supported predicate
children plus an unsupported ``t:HasAttachments`` sibling. Per this project's
non-negotiable test-integrity rule (CLAUDE.md:
never weaken/change a test that encodes correct behaviour without the
maintainer's explicit sign-off), that test was left untouched. Unlike the
Exceptions case, this residual risk is NOT fully closed by Layer 2 — it is a
recorded, open follow-up (not fixed here): a partially-lowered rule can fire
on messages the user's full, unlowered condition set would have excluded.

**Response-envelope shape:** UpdateInboxRulesResponse is a ResponseMessageType
DIRECTLY (ResponseClass attribute + ``m:ResponseCode`` on the response element)
— NOT the ``m:ResponseMessages`` batch wrapper; ``soap.operation_response``
would emit the wrong shape and break real clients. The failure
answer is the validation error described above.

Known limitations (deliberate, not silent gaps):

- The ``m:MailboxSmtpAddress`` request child (delegate-scoped write) is ignored;
  the write always scopes to ``ctx.mailbox``.
- ``m:RemoveOutlookRuleBlob`` is ignored — no MAPI PidTagRuleMessage blob is
  stored, so there is nothing to remove.
- Unsupported RulePredicate condition children (importance/sensitivity, sizes,
  dates, ...) round-trip VERBATIM through the stored envelope but are NOT
  lowered into the predicate string, so the engine does not evaluate them
  (the item-05 first-cut matcher set) — UNLESS they are the ONLY children of
  ``t:Conditions``, in which case the batch is rejected rather than silently
  admitted as match-all (see "Condition accept-then-widen guard" above). A
  partial mix of supported and unsupported children is still admitted and
  still round-trips — a recorded, open residual-risk follow-up, not a bug
  fixed here (same section).
- A non-empty ``t:Exceptions`` block round-trips VERBATIM and is ALWAYS
  admitted, regardless of size — it is never rejected at write time.
  ``rules/engine.py::compile_rule_predicate`` is the sole, sufficient guard
  against it silently misfiring: a non-empty ``exceptions_xml`` there always
  compiles to a never-match predicate, so the stored rule is safely inert
  rather than over-broad (see "Condition accept-then-widen guard" above).
"""

from __future__ import annotations

import json
from uuid import uuid4
from xml.etree.ElementTree import Element
from xml.sax.saxutils import escape

from sqlalchemy import select

from ...rules import changes
from ...rules.lowering import (
    PREDICATE_ORDER,
    first_child,
    in_sequence_order,
    local_name,
    predicate_query,
    verbatim_xml,
)
from ...rules.safeguards import (
    RuleProblemError,
    check_destinations,
    check_mailbox_cap,
    check_rule_cap,
    destination_pairs,
    rule_destinations,
)
from ...store import InboxRule
from ..folders import folder_for_reference
from ..soap import response_head
from .base import EwsContext, operation

#: The explicit action ACCEPT-list — every allowed action either stays local
#: (no outbound/submission path) or resends FROM the mailbox owner (forward /
#: forwardAsAttachment / ServerReplyWithMessage — SPF/DKIM-aligned, no SRS
#: needed). Anything else is a validation error, never a
#: silent drop or an accepted-then-inert row. ``RedirectToRecipients`` is
#: deliberately NOT here: it is admitted dynamically, gated on SRS config
#: (see :func:`_srs_configured` / :func:`_parse_actions`), so a fixed
#: membership check can never accept it when SRS is off.
_ACTION_ACCEPT_LIST = frozenset(
    {
        "MoveToFolder",
        "CopyToFolder",
        "Delete",
        "MarkAsRead",
        "AssignCategories",
        "StopProcessingRules",
        "ForwardToRecipients",
        "ForwardAsAttachmentToRecipients",
        "ServerReplyWithMessage",
    }
)

_PREDICATE_NAMES = frozenset(PREDICATE_ORDER)
ACTION_ORDER = (
    "AssignCategories",
    "CopyToFolder",
    "Delete",
    "ForwardAsAttachmentToRecipients",
    "ForwardToRecipients",
    "MarkImportance",
    "MarkAsRead",
    "MoveToFolder",
    "PermanentDelete",
    "RedirectToRecipients",
    "SendSMSAlertToRecipients",
    "ServerReplyWithMessage",
    "StopProcessingRules",
)
_ACTION_NAMES = frozenset(ACTION_ORDER)


def _action_uri(name: str) -> str:
    """``Action:<name>`` for an action the schema names, else the ``Actions`` section."""
    return f"Action:{name}" if name in _ACTION_NAMES else "Actions"


def _condition_uri(section: str, name: str) -> str:
    """``Condition:<name>`` / ``Exception:<name>`` for a predicate the schema names, else the
    whole ``Conditions`` / ``Exceptions`` section."""
    return f"{section}:{name}" if name in _PREDICATE_NAMES else f"{section}s"


class _RuleError(Exception):
    """One rule operation failed validation: a ``t:RuleValidationErrorType``.

    ``field_uri`` is a ``t:RuleFieldURIType`` member, ``error_code`` a
    ``t:RuleValidationErrorCodeType`` member; ``value`` is what was wrong ("" if nothing in
    particular).
    """

    def __init__(self, field_uri: str, error_code: str, message: str, value: str = "") -> None:
        super().__init__(f"{field_uri}: {error_code}")
        self.field_uri = field_uri
        self.error_code = error_code
        self.message = message
        self.value = value


# --------------------------------------------------------------------------- #
# RuleType parser
# --------------------------------------------------------------------------- #


def _is_true(element: Element) -> bool:
    return (element.text or "").strip().lower() in ("true", "1")


def _target_fid(ctx: EwsContext, action_el: Element) -> int:
    """The store fid of a MoveToFolder/CopyToFolder target, own mailbox only.

    An unresolvable reference — malformed, deleted, or another mailbox's folder
    (cross-mailbox rule targets are out) — is a validation error.
    """
    reference = next(
        (
            child
            for child in action_el
            if local_name(child.tag) in ("FolderId", "DistinguishedFolderId")
        ),
        None,
    )
    folder = (
        folder_for_reference(ctx.session, ctx.mailbox, reference) if reference is not None else None
    )
    if folder is None or folder.mailbox_id != ctx.mailbox.id:
        raise _RuleError(
            _action_uri(local_name(action_el.tag)),
            "FolderDoesNotExist",
            "The folder does not exist in the mailbox.",
            (reference.get("Id") or "") if reference is not None else "",
        )
    return folder.fid


def _forward_addresses(action_el: Element) -> list[str]:
    """The recipient list of a ForwardToRecipients/ForwardAsAttachmentToRecipients
    action.

    Both actions are an ``ArrayOfEmailAddressesType`` ([MS-OXWSRULES]) — one
    ``t:Address`` (EmailAddressType) child per recipient (Microsoft Learn
    ForwardToRecipients: ``<ForwardToRecipients><Address/></ForwardToRecipients>``),
    the SAME ``t:Address``-per-entry shape the FromAddresses/SentToAddresses
    *conditions* use, NOT the ``t:Mailbox``-per-entry ``ArrayOfRecipientsType`` a
    MessageType's ToRecipients uses. Each ``t:Address`` is matched on its
    ``t:EmailAddress`` (falling back to ``t:Name``) — the same fallback order as
    :func:`~pyexchangeserver.rules.lowering.condition_values`.
    """
    values: list[str] = []
    for child in action_el:
        if local_name(child.tag) != "Address":
            continue
        for element in ("EmailAddress", "Name"):
            box_child = first_child(child, element)
            if box_child is not None and box_child.text and box_child.text.strip():
                values.append(box_child.text.strip())
                break
    return values


def _recipients_of(
    ctx: EwsContext, action_el: Element, existing: frozenset[str] = frozenset()
) -> list[str]:
    """The addresses of a forward / redirect action: at least one, each a single plain address that
    is not the mailbox's own, and (when the domain forbids outside forwarding) a hosted one --
    :func:`pyexchangeserver.rules.safeguards.check_destinations`, the checks the webmail editor
    makes too. A refusal is an ``InvalidValue`` validation error on the action."""
    addresses = _forward_addresses(action_el)
    name = local_name(action_el.tag)
    if not addresses:
        raise _RuleError(
            _action_uri(name),
            "MissingParameter",
            "The action names no recipient.",
        )
    try:
        return check_destinations(ctx.session, ctx.mailbox, name, addresses, existing=existing)
    except RuleProblemError as problem:
        raise _RuleError(
            _action_uri(name), "InvalidValue", problem.message, problem.value
        ) from None


def _srs_configured(ctx: EwsContext) -> bool:
    """Whether ``ctx.config`` carries a usable SRS secret + domain.

    The single gate ``RedirectToRecipients`` admission checks — ``None``
    config (a config-less test/caller) or either field unset means "SRS off",
    so the action stays a validation error rather than an
    accepted-then-inert row.
    """
    config = ctx.config
    return config is not None and bool(config.srs_secret) and bool(config.srs_domain)


def _parse_actions(
    ctx: EwsContext, actions_el: Element, rule: InboxRule
) -> tuple[list[dict[str, object]], bool]:
    """t:Actions -> (the stored action list in client-sent order, is_stop).

    Every child must be on :data:`_ACTION_ACCEPT_LIST`, OR be
    ``RedirectToRecipients`` with SRS configured (:func:`_srs_configured`);
    anything else raises a validation error (the SRS-off redirect
    decline). Boolean actions sent as ``false`` are explicit no-ops and are
    not stored. A forward/redirect action with an empty (or unresolvable)
    recipient list is also a validation error (``MissingParameter``) — an accepted rule
    that could never forward anywhere would be a correctness lie, same as the
    accept-list rejection itself. ``ServerReplyWithMessage`` carries no
    recipient list (the reply always targets the original sender at delivery
    time) but the SAME "could never fire" logic applies to its ``Id``: a
    missing/empty ``Id`` is a validation error.
    """
    actions: list[dict[str, object]] = []
    is_stop = False
    try:  # what the rule names already: sent again unchanged, it is not refused for it
        stored = json.loads(rule.actions_json or "[]")
    except ValueError:
        stored = []
    existing = rule_destinations(stored if isinstance(stored, list) else [])
    for child in actions_el:
        name = local_name(child.tag)
        if name == "RedirectToRecipients":
            if not _srs_configured(ctx):
                raise _RuleError(
                    _action_uri(name),
                    "UnsupportedRule",
                    "Redirecting mail is not available on this server.",
                )
        elif name not in _ACTION_ACCEPT_LIST:
            raise _RuleError(
                _action_uri(name), "UnsupportedRule", f"The action {name} is not supported."
            )
        if name == "MoveToFolder":
            actions.append({"move": _target_fid(ctx, child)})
        elif name == "CopyToFolder":
            actions.append({"copy": _target_fid(ctx, child)})
        elif name == "MarkAsRead":
            if _is_true(child):
                actions.append({"markRead": True})
        elif name == "AssignCategories":
            names = [(s.text or "") for s in child if local_name(s.tag) == "String"]
            actions.append({"categorize": names})
        elif name == "Delete":
            if _is_true(child):
                actions.append({"delete": True})
        elif name == "ForwardToRecipients":
            actions.append({"forward": _recipients_of(ctx, child, frozenset(existing))})
        elif name == "ForwardAsAttachmentToRecipients":
            actions.append({"forwardAsAttachment": _recipients_of(ctx, child, frozenset(existing))})
        elif name == "RedirectToRecipients":
            actions.append({"redirect": _recipients_of(ctx, child, frozenset(existing))})
        elif name == "ServerReplyWithMessage":
            template_id = (child.get("Id") or "").strip()
            if not template_id:
                raise _RuleError(
                    _action_uri(name),
                    "MissingParameter",
                    "The reply template (Id) is missing.",
                )
            actions.append({"replyWithMessage": template_id})
        elif _is_true(child):  # StopProcessingRules
            actions.append({"stop": True})
            is_stop = True
    try:
        check_rule_cap(actions, before=existing)
    except RuleProblemError as problem:
        raise _RuleError("Actions", "InvalidValue", problem.message) from None
    return actions, is_stop


def _apply_rule_element(ctx: EwsContext, rule: InboxRule, rule_el: Element) -> None:
    """Apply the fields present on a t:Rule to the row (Create and Set share
    this; absent fields keep their current/default values — Set is field-mutate
    and never touches ``rule_id``).

    ``t:Conditions``/``t:Exceptions`` form one predicate unit: when either is
    present the whole ``conditions_json`` envelope (predicate + both verbatim
    blobs) is recomputed from what was sent — UNLESS the accept-then-widen
    guard below rejects the whole batch first (module docstring's "Condition
    accept-then-widen guard"): ``t:Conditions`` with children that all failed
    to lower (empty predicate) is a validation error. ``t:Exceptions``
    is NOT rejected here at any size — it is captured verbatim into
    ``exceptions_xml`` for a faithful Get round-trip, and neutralized instead
    at delivery time by ``rules/engine.py::compile_rule_predicate`` (a
    non-empty ``exceptions_xml`` there compiles to a never-match predicate).
    That split is deliberate, not an oversight: unlike Conditions, admission
    has no useful partial-lowering signal to reject on for Exceptions (NOTHING
    under it is ever lowered), so the only choice at write time is "refuse the
    rule outright" or "accept it and make evaluation refuse to fire it" — the
    latter was chosen because it preserves the round-trip fidelity a stored
    rule with an unsupported condition already gets elsewhere in this module,
    at no cost: Layer 2 already guarantees the rule cannot silently misfire.
    """
    display = first_child(rule_el, "DisplayName")
    if display is not None:
        rule.display_name = display.text or ""
    priority = first_child(rule_el, "Priority")
    if priority is not None:
        try:
            rule.priority = int((priority.text or "").strip())
        except ValueError:
            raise _RuleError(
                "Priority", "InvalidValue", "The priority is not a number.", priority.text or ""
            ) from None
    enabled = first_child(rule_el, "IsEnabled")
    if enabled is not None:
        rule.is_enabled = _is_true(enabled)
    conditions = first_child(rule_el, "Conditions")
    exceptions = first_child(rule_el, "Exceptions")
    if conditions is not None or exceptions is not None:
        predicate = predicate_query(conditions)
        # "Had children but lowered to nothing" — NOT "predicate is empty" —
        # is the discriminator: a rule with no t:Conditions at all, or an
        # EMPTY <t:Conditions/>, never reaches this branch (len() == 0) and
        # stays legitimately unconditional ([MS-OXWSRULES]). Only
        # t:Conditions is refused here — t:Exceptions is deliberately NOT
        # rejected at admission (see the module docstring's "Condition
        # accept-then-widen guard": Exceptions round-trip on purpose, and
        # rules/engine.py::compile_rule_predicate neutralizes a non-empty
        # exceptions_xml at evaluation time instead — that is the sole and
        # sufficient guard for this half, not a gap left here).
        if conditions is not None and len(conditions) > 0 and not predicate:
            first = local_name(conditions[0].tag)
            raise _RuleError(
                _condition_uri("Condition", first),
                "UnsupportedRule",
                f"The condition {first} is not supported, and a rule with no condition it can "
                "evaluate would apply to every message.",
            )
        rule.conditions_json = json.dumps(
            {
                "predicate": predicate,
                "conditions_xml": verbatim_xml(in_sequence_order(conditions, PREDICATE_ORDER)),
                "exceptions_xml": verbatim_xml(in_sequence_order(exceptions, PREDICATE_ORDER)),
            }
        )
    actions_el = first_child(rule_el, "Actions")
    if actions_el is not None:
        actions, is_stop = _parse_actions(ctx, actions_el, rule)
        rule.actions_json = json.dumps(actions)
        rule.is_stop = is_stop


# --------------------------------------------------------------------------- #
# Operations
# --------------------------------------------------------------------------- #


def _rule_by_id(ctx: EwsContext, rule_id: str) -> InboxRule:
    """The mailbox's rule named by RuleId, else a ``RuleNotFound`` validation error."""
    rule = None
    if rule_id:
        rule = ctx.session.scalar(
            select(InboxRule).where(
                InboxRule.mailbox_id == ctx.mailbox.id, InboxRule.rule_id == rule_id
            )
        )
    if rule is None:
        raise _RuleError("RuleId", "RuleNotFound", "The rule was not found.", rule_id)
    return rule


def _rule_id_text(parent: Element | None) -> str:
    element = first_child(parent, "RuleId") if parent is not None else None
    return (element.text or "").strip() if element is not None else ""


def _create(ctx: EwsContext, op_el: Element) -> None:
    rule_el = first_child(op_el, "Rule")
    if rule_el is None:
        raise _RuleError("RuleId", "MissingParameter", "The operation carries no rule.")
    rule = InboxRule(mailbox_id=ctx.mailbox.id, rule_id=uuid4().hex)
    _apply_rule_element(ctx, rule, rule_el)
    ctx.session.add(rule)


def _set(ctx: EwsContext, op_el: Element) -> None:
    rule_el = first_child(op_el, "Rule")
    rule = _rule_by_id(ctx, _rule_id_text(rule_el))
    if rule_el is not None:  # always true past _rule_by_id; narrows for the checker
        _apply_rule_element(ctx, rule, rule_el)


def _delete(ctx: EwsContext, op_el: Element) -> None:
    ctx.session.delete(_rule_by_id(ctx, _rule_id_text(op_el)))


# --------------------------------------------------------------------------- #
# Handler
# --------------------------------------------------------------------------- #


def _response(response_class: str, response_code: str, errors_xml: str = "") -> str:
    """UpdateInboxRulesResponse is a ResponseMessageType directly (no wrapper)."""
    return (
        f'<m:UpdateInboxRulesResponse ResponseClass="{response_class}">'
        f"{response_head(response_class, response_code)}{errors_xml}"
        "</m:UpdateInboxRulesResponse>"
    )


def _validation_errors_xml(failures: list[tuple[int, _RuleError]]) -> str:
    """``m:RuleOperationErrors``: one ``t:RuleOperationError`` per failed operation."""
    operations = "".join(
        "<t:RuleOperationError>"
        f"<t:OperationIndex>{index}</t:OperationIndex>"
        "<t:ValidationErrors><t:Error>"
        f"<t:FieldURI>{error.field_uri}</t:FieldURI>"
        f"<t:ErrorCode>{error.error_code}</t:ErrorCode>"
        f"<t:ErrorMessage>{escape(error.message)}</t:ErrorMessage>"
        f"<t:FieldValue>{escape(error.value)}</t:FieldValue>"
        "</t:Error></t:ValidationErrors>"
        "</t:RuleOperationError>"
        for index, error in failures
    )
    return f"<m:RuleOperationErrors>{operations}</m:RuleOperationErrors>"


@operation("UpdateInboxRules")
def handle_update_inbox_rules(ctx: EwsContext) -> str:
    operations = first_child(ctx.request, "Operations")
    before = changes.snapshot(ctx.session, ctx.mailbox)
    pairs_before = destination_pairs(ctx.session, ctx.mailbox)
    savepoint = ctx.session.begin_nested()
    failures: list[tuple[int, _RuleError]] = []
    for index, op_el in enumerate(operations if operations is not None else ()):
        name = local_name(op_el.tag)
        try:
            if name == "CreateRuleOperation":
                _create(ctx, op_el)
            elif name == "SetRuleOperation":
                _set(ctx, op_el)
            elif name == "DeleteRuleOperation":
                _delete(ctx, op_el)
            else:
                raise _RuleError(
                    "IsNotSupported", "UnsupportedRule", f"The operation {name} is not supported."
                )
        except _RuleError as error:
            failures.append((index, error))  # keep validating: every failure comes back
    after = changes.snapshot(ctx.session, ctx.mailbox) if not failures else before
    if not failures and after != before:
        try:  # (a rule set that sends to too many addresses in all is one more failed operation)
            check_mailbox_cap(ctx.session, ctx.mailbox, pairs_before)
        except RuleProblemError as problem:
            last = len(operations) - 1 if operations is not None and len(operations) else 0
            failures.append((last, _RuleError("Actions", "InvalidValue", problem.message)))
    if failures:
        # All-or-nothing: ANY invalid operation rolls the ENTIRE batch back —
        # zero rows persist ([MS-OXWSRULES] §3.1.4.2).
        savepoint.rollback()
        return _response(
            "Error", "ErrorInboxRulesValidationError", _validation_errors_xml(failures)
        )
    savepoint.commit()
    # A rule that sends and was not, or was off, or sent elsewhere: the owner is told in the Inbox
    # (the webmail editor tells them the same way).
    # EWS asks for the password only, so for an account with two-step the rule is stored off until
    # the owner confirms it in webmail with the code too (``hold``).
    changes.notify(
        ctx.session,
        ctx.mailbox,
        before,
        source="an email program (EWS)",
        client=ctx.client,
        hold=True,
        actor=ctx.user.primary_address if ctx.user.id != ctx.mailbox.owner_user_id else "",
    )
    return _response("Success", "NoError")
