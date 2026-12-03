"""GetInboxRules ([MS-OXWSRULES] §3.1.4.1) — the rules read path.

Returns the mailbox's :class:`~pyexchangeserver.store.InboxRule` rows in
deterministic ``(priority ASC, id ASC)`` order (duplicate priorities are
permitted, so the id tiebreak keeps evaluation and Get ordering identical).

**Response-envelope shape:** GetInboxRulesResponse is a ResponseMessageType
DIRECTLY — the ResponseClass attribute and ``m:ResponseCode`` sit on the
response element itself, with ``m:InboxRules`` after — NOT the
``m:ResponseMessages`` batch wrapper. The response is therefore hand-rolled
(the ``userconfiguration._get_response`` precedent); ``soap.operation_response``
would emit the wrong shape and break real clients. An empty rule set yields an
empty ``m:InboxRules`` element with Success.

Known limitations (deliberate, not silent gaps):

- The ``m:MailboxSmtpAddress`` request child (a delegate-scoped read of another
  mailbox's rules) is ignored; the read always scopes to ``ctx.mailbox``.

``m:OutlookRuleBlobExists`` "MUST be present" ([MS-OXWSRULES] 3.1.4.1.3.2). It is ``false``: no
MAPI PidTagRuleMessage blob is stored here, so that is what the server knows. (The first
version omitted the element, reasoning that ``false`` would misstate it; it does not -- the
blob never exists.)
"""

from __future__ import annotations

import json
from typing import Any
from xml.sax.saxutils import escape, quoteattr

from sqlalchemy import select

from ...store import InboxRule
from ..folders import encode_folder_id
from ..soap import response_head
from .base import EwsContext, operation
from .updateinboxrules import ACTION_ORDER

# --------------------------------------------------------------------------- #
# RuleType serializer
# --------------------------------------------------------------------------- #


def serialize_rule(rule: InboxRule) -> str:
    """The ``t:Rule`` (RuleType) fragment for one stored rule.

    ``RuleId``/``DisplayName``/``Priority``/``IsEnabled`` come from first-class
    columns (they drive ordering and Set addressing); ``IsInError`` is always
    false (no per-rule error state is stored). The ``t:Conditions`` and
    ``t:Exceptions`` sub-XML is re-emitted verbatim from the ``conditions_json``
    envelope's ``conditions_xml``/``exceptions_xml`` values, so the Get
    round-trip keeps byte fidelity for free; ``t:Actions`` is rebuilt from the
    ``actions_json`` action list in its stored (client-sent) order.
    """
    parts = [
        f"<t:RuleId>{escape(rule.rule_id)}</t:RuleId>",
        f"<t:DisplayName>{escape(rule.display_name)}</t:DisplayName>",
        f"<t:Priority>{rule.priority}</t:Priority>",
        f"<t:IsEnabled>{'true' if rule.is_enabled else 'false'}</t:IsEnabled>",
        "<t:IsInError>false</t:IsInError>",
    ]
    envelope = _conditions_envelope(rule)
    parts.append(str(envelope.get("conditions_xml") or ""))
    parts.append(str(envelope.get("exceptions_xml") or ""))
    parts.append(_serialize_actions(rule))
    return f"<t:Rule>{''.join(parts)}</t:Rule>"


def _conditions_envelope(rule: InboxRule) -> dict[str, Any]:
    """The parsed ``conditions_json`` envelope; empty when absent or malformed."""
    try:
        data = json.loads(rule.conditions_json or "{}")
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _serialize_actions(rule: InboxRule) -> str:
    """``t:Actions`` rebuilt from the stored action list, in the schema's sequence order.

    ``t:RuleActionsType`` is an ``xs:sequence`` (AssignCategories, CopyToFolder, Delete, ...,
    StopProcessingRules): the actions are served in that order whatever order the client sent
    them in -- the stored list keeps the client's order for the executor.

    The list grammar is the executor's (models.InboxRule docstring):
    ``{"move": fid} | {"copy": fid} | {"markRead": true} | {"categorize":
    [names]} | {"delete": true} | {"stop": true} | {"forward": [addr, ...]} |
    {"forwardAsAttachment": [addr, ...]} | {"redirect": [addr, ...]} |
    {"replyWithMessage": <itemId>}`` — every action the write path's
    accept-list (plus the dynamically-gated RedirectToRecipients) admits.
    Empty list → no ``t:Actions`` element.
    """
    try:
        actions = json.loads(rule.actions_json or "[]")
    except ValueError:
        actions = []
    parts: list[str] = []
    for action in actions if isinstance(actions, list) else []:
        if not isinstance(action, dict):
            continue
        if "move" in action:
            parts.append(_folder_action("MoveToFolder", rule.mailbox_id, action["move"]))
        elif "copy" in action:
            parts.append(_folder_action("CopyToFolder", rule.mailbox_id, action["copy"]))
        elif action.get("markRead"):
            parts.append("<t:MarkAsRead>true</t:MarkAsRead>")
        elif "categorize" in action:
            names = "".join(
                f"<t:String>{escape(str(name))}</t:String>" for name in action["categorize"]
            )
            parts.append(f"<t:AssignCategories>{names}</t:AssignCategories>")
        elif action.get("delete"):
            parts.append("<t:Delete>true</t:Delete>")
        elif "forward" in action:
            parts.append(_forward_action("ForwardToRecipients", action["forward"]))
        elif "forwardAsAttachment" in action:
            parts.append(
                _forward_action("ForwardAsAttachmentToRecipients", action["forwardAsAttachment"])
            )
        elif "redirect" in action:
            parts.append(_forward_action("RedirectToRecipients", action["redirect"]))
        elif "replyWithMessage" in action:
            # quoteattr, not escape: this Id is client-supplied (stored verbatim by
            # UpdateInboxRules) and may contain `"`, which escape() does not encode —
            # quoteattr both escapes it and supplies its own surrounding quotes.
            parts.append(
                f"<t:ServerReplyWithMessage Id={quoteattr(str(action['replyWithMessage']))}/>"
            )
        elif action.get("stop"):
            parts.append("<t:StopProcessingRules>true</t:StopProcessingRules>")
    if not parts:
        return ""
    parts.sort(key=_action_rank)
    return f"<t:Actions>{''.join(parts)}</t:Actions>"


def _action_rank(part: str) -> int:
    """The position of a serialized action in the schema sequence (``<t:Name`` ...)."""
    name = part[len("<t:") :].split(">", 1)[0].split("/", 1)[0].split(" ", 1)[0]
    return ACTION_ORDER.index(name) if name in ACTION_ORDER else len(ACTION_ORDER)


def _folder_action(name: str, mailbox_id: int, fid: Any) -> str:
    """A MoveToFolder/CopyToFolder TargetFolderIdType over a stored store fid."""
    return f'<t:{name}><t:FolderId Id="{encode_folder_id(mailbox_id, int(fid))}"/></t:{name}>'


def _forward_action(name: str, addresses: Any) -> str:
    """A ForwardToRecipients/ForwardAsAttachmentToRecipients ArrayOfEmailAddressesType.

    Per [MS-OXWSRULES] these two rule actions are ``ArrayOfEmailAddressesType`` —
    one ``<t:Address>`` (EmailAddressType) child per recipient (Microsoft Learn
    ForwardToRecipients: ``<ForwardToRecipients><Address/></ForwardToRecipients>``),
    NOT the ``ArrayOfRecipientsType`` ``<t:Mailbox>`` shape a MessageType's
    ToRecipients/CcRecipients use. Only the bare address is stored, emitted as the
    Address's ``<t:EmailAddress>`` (no ``t:Name``).
    """
    entries = addresses if isinstance(addresses, list) else []
    body = "".join(
        f"<t:Address><t:EmailAddress>{escape(str(address))}</t:EmailAddress></t:Address>"
        for address in entries
    )
    return f"<t:{name}>{body}</t:{name}>"


# --------------------------------------------------------------------------- #
# Handler
# --------------------------------------------------------------------------- #


def _response(response_class: str, response_code: str, inner: str = "") -> str:
    """GetInboxRulesResponse is a ResponseMessageType directly (no wrapper)."""
    return (
        f'<m:GetInboxRulesResponse ResponseClass="{response_class}">'
        f"{response_head(response_class, response_code)}{inner}"
        "</m:GetInboxRulesResponse>"
    )


@operation("GetInboxRules")
def handle_get_inbox_rules(ctx: EwsContext) -> str:
    rules = ctx.session.scalars(
        select(InboxRule)
        .where(InboxRule.mailbox_id == ctx.mailbox.id)
        .order_by(InboxRule.priority, InboxRule.id)
    )
    inner = (
        "<m:OutlookRuleBlobExists>false</m:OutlookRuleBlobExists>"
        f"<m:InboxRules>{''.join(serialize_rule(rule) for rule in rules)}</m:InboxRules>"
    )
    return _response("Success", "NoError", inner)
