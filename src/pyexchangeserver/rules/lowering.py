"""The lowering of an inbox rule's conditions: what ``t:Conditions`` becomes in the store.

One implementation for both doors to the rules (EWS ``UpdateInboxRules`` and the webmail rules
editor): the AQS predicate string the engine evaluates, and the verbatim ``t:``-prefixed XML that
``GetInboxRules`` echoes. It works on ElementTree elements in the EWS namespaces but imports
nothing from ``ews/`` (the web may reach it through the rules editor and must never import the
protocol code); ``ews/operations/updateinboxrules.py`` imports it from here.
"""

from __future__ import annotations

from xml.etree.ElementTree import Element
from xml.sax.saxutils import escape, quoteattr

# The two EWS namespaces (the same strings as ``ews.soap.NS_T`` / ``NS_M``; a test pins them equal).
NS_M = "http://schemas.microsoft.com/exchange/services/2006/messages"
NS_T = "http://schemas.microsoft.com/exchange/services/2006/types"


def local_name(tag: str) -> str:
    """The local part of an ElementTree ``{namespace}tag`` name."""
    return tag.rsplit("}", 1)[-1]


def first_child(element: Element, local: str) -> Element | None:
    """First direct child whose local-name is ``local`` (namespace-agnostic)."""
    return next((child for child in element if local_name(child.tag) == local), None)


#: Supported condition RulePredicate local-name -> AQS field prefix (the
#: first-cut from/subject/body-contains + sent-to set the evaluator handles).
_CONDITION_FIELDS = {
    "ContainsSubjectStrings": "subject",
    "ContainsBodyStrings": "body",
    "FromAddresses": "from",
    "SentToAddresses": "to",
}


#: The members of ``t:RulePredicatesType`` and ``t:RuleActionsType`` in their schema SEQUENCE order,
#: which is also how ``t:RuleFieldURIType`` names them ([MS-OXWSRULES] 3.1.4.2.4.1). A failure on a
#: child outside them is reported on the whole section instead.
PREDICATE_ORDER = (
    "Categories",
    "ContainsBodyStrings",
    "ContainsHeaderStrings",
    "ContainsRecipientStrings",
    "ContainsSenderStrings",
    "ContainsSubjectOrBodyStrings",
    "ContainsSubjectStrings",
    "FlaggedForAction",
    "FromAddresses",
    "FromConnectedAccounts",
    "HasAttachments",
    "Importance",
    "IsApprovalRequest",
    "IsAutomaticForward",
    "IsAutomaticReply",
    "IsEncrypted",
    "IsMeetingRequest",
    "IsMeetingResponse",
    "IsNDR",
    "IsPermissionControlled",
    "IsReadReceipt",
    "IsSigned",
    "IsVoicemail",
    "ItemClasses",
    "MessageClassifications",
    "NotSentToMe",
    "SentCcMe",
    "SentOnlyToMe",
    "SentToAddresses",
    "SentToMe",
    "SentToOrCcMe",
    "Sensitivity",
    "WithinDateRange",
    "WithinSizeRange",
)


# --------------------------------------------------------------------------- #
# Verbatim sub-XML capture
# --------------------------------------------------------------------------- #

_NS_PREFIXES = {NS_T: "t", NS_M: "m"}


def _qname(tag: str) -> str:
    """An ElementTree ``{namespace}local`` name as its ``t:``/``m:`` wire form."""
    if tag.startswith("{"):
        namespace, local = tag[1:].split("}", 1)
        prefix = _NS_PREFIXES.get(namespace)
        return f"{prefix}:{local}" if prefix is not None else local
    return tag


def in_sequence_order(element: Element | None, order: tuple[str, ...]) -> Element | None:
    """``element`` with its children in the schema's SEQUENCE order (a copy; None stays None).

    ``t:RulePredicatesType`` and ``t:RuleActionsType`` are ``xs:sequence``: a client that sent its
    conditions in another order (this server accepted them) would have them echoed by
    GetInboxRules in an order no schema allows. Exchange serves them in the sequence order, and
    so does this; a child the schema does not name keeps its place after the named ones.
    """
    if element is None:
        return None
    rank = {name: index for index, name in enumerate(order)}
    ordered = sorted(element, key=lambda child: rank.get(local_name(child.tag), len(order)))
    copy = Element(element.tag, element.attrib)
    copy.text = element.text
    copy.extend(ordered)
    return copy


def verbatim_xml(element: Element | None) -> str:
    """Re-emit a request subtree as ``t:``-prefixed XML (the envelope declares
    the prefixes), preserving child order, attributes, and text — the stored
    ``conditions_xml``/``exceptions_xml`` the Get round-trip echoes."""
    if element is None:
        return ""
    tag = _qname(element.tag)
    attrs = "".join(f" {_qname(name)}={quoteattr(value)}" for name, value in element.attrib.items())
    content = escape(element.text) if element.text else ""
    for child in element:
        content += verbatim_xml(child)
        if child.tail:
            content += escape(child.tail)
    if not content:
        return f"<{tag}{attrs}/>"
    return f"<{tag}{attrs}>{content}</{tag}>"


# --------------------------------------------------------------------------- #
# Predicate lowering (t:Conditions -> one storable AQS query string)
# --------------------------------------------------------------------------- #


def _aqs_term(field: str, value: str) -> str:
    """One ``field:value`` AQS term; quoted when the value needs it.

    The AQS tokenizer has no quote escape, so double quotes (straight or curly)
    are stripped from the value; a value with whitespace or parens is emitted
    as a quoted phrase. An empty value yields no term.
    """
    text = value.replace('"', "").replace("“", "").replace("”", "").strip()
    if not text:
        return ""
    if any(ch.isspace() or ch in "()" for ch in text):
        return f'{field}:"{text}"'
    return f"{field}:{text}"


def _condition_values(predicate_el: Element) -> list[str]:
    """The match strings of one supported RulePredicate child.

    String-carrying predicates list ``t:String`` children; address-carrying
    ones list ``t:Address`` (EmailAddressType) children, matched on their
    ``t:EmailAddress`` (falling back to ``t:Name``).
    """
    if local_name(predicate_el.tag) in ("FromAddresses", "SentToAddresses"):
        values: list[str] = []
        for address in predicate_el:
            if local_name(address.tag) != "Address":
                continue
            for element in ("EmailAddress", "Name"):
                child = first_child(address, element)
                if child is not None and child.text and child.text.strip():
                    values.append(child.text.strip())
                    break
        return values
    return [
        (child.text or "").strip() for child in predicate_el if local_name(child.tag) == "String"
    ]


def predicate_query(conditions: Element | None) -> str:
    """Lower the supported t:Conditions children into one AQS query string.

    Terms are AND-joined across predicate children (the parser's implicit AND);
    multiple strings within ONE child are OR-grouped in parens ([MS-OXORULE]
    any-of-these semantics). Unsupported children are skipped here — they still
    round-trip verbatim via ``conditions_xml`` (a recorded evaluation deferral,
    never a silent drop of the stored rule text) — EXCEPT when skipping leaves
    nothing lowered at all: the caller (:func:`_apply_rule_element`) rejects
    that shape typed rather than storing an empty string, because an empty
    predicate reads as MATCH-ALL at delivery time
    (``rules/engine.py::compile_rule_predicate``), and accepting a rule whose
    only conditions were all unsupported would silently turn it universal —
    see the module docstring's "Condition accept-then-widen guard".
    """
    if conditions is None:
        return ""
    groups: list[str] = []
    for child in conditions:
        field = _CONDITION_FIELDS.get(local_name(child.tag))
        if field is None:
            continue
        terms = [term for value in _condition_values(child) if (term := _aqs_term(field, value))]
        if not terms:
            continue
        groups.append(terms[0] if len(terms) == 1 else f"({' OR '.join(terms)})")
    return " ".join(groups)
