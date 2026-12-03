"""Unit corpus for the AQS/KQL QueryString keyword-mapper (:mod:`ews.aqs`).

Pure-module tests: build transient ORM items in memory (no session), compile a
predicate from a query string, and assert which items it admits. Every honored
field, phrase/smart-quote handling, the boolean grammar + precedence, the Kleene
three-valued rulings for unknown fields, and the never-error parse fallback.
"""

from __future__ import annotations

import pytest

from pyexchangeserver.ews.aqs import (
    compile_predicate,
    parse_query_string,
    unknown_field_terms,
)
from pyexchangeserver.store import Attachment, Item, Recipient, RecipientType


def _item(
    *,
    subject: str = "",
    body_preview: str = "",
    to: tuple[tuple[str, str], ...] = (),
    cc: tuple[tuple[str, str], ...] = (),
    orig: tuple[tuple[str, str], ...] = (),
    sender: tuple[tuple[str, str], ...] = (),
    attachments: tuple[str, ...] = (),
) -> Item:
    """A transient Item with the promoted fields the matchers read."""
    item = Item(subject=subject, body_preview=body_preview)
    for kind, rows in (
        (RecipientType.TO, to),
        (RecipientType.CC, cc),
        (RecipientType.ORIG, orig),
        (RecipientType.SENDER, sender),
    ):
        for display_name, email in rows:
            item.recipients.append(
                Recipient(recipient_type=kind, display_name=display_name, email_address=email)
            )
    for name in attachments:
        item.attachments.append(Attachment(name=name))
    return item


def _matches(query: str, item: Item) -> bool:
    return compile_predicate(parse_query_string(query))(item)


# --------------------------------------------------------------------------- #
# Sample items shared across the honored-field cases.
# --------------------------------------------------------------------------- #

REPORT = _item(subject="Quarterly Report", body_preview="the numbers are in")
TO_ALICE = _item(subject="Hello", to=(("Alice Example", "alice@example.com"),))
FROM_ALICE = _item(subject="Re: Hello", orig=(("Alice Example", "alice@example.com"),))
SENDER_ALICE = _item(subject="Delegated", sender=(("Alice Example", "alice@example.com"),))
CC_BOB = _item(subject="Memo", cc=(("Bob Sender", "bob@example.net"),))
WITH_ATTACH = _item(subject="Invoice", attachments=("invoice.pdf",))
NO_ATTACH = _item(subject="Plain")


@pytest.mark.parametrize(
    ("query", "item", "expected"),
    [
        # Bare term hits subject, body, and any participant.
        ("report", REPORT, True),
        ("numbers", REPORT, True),
        ("alice", TO_ALICE, True),
        ("alice", CC_BOB, False),
        # subject:
        ("subject:report", REPORT, True),
        ("subject:report", TO_ALICE, False),
        # body:/content:/contents: -> body_preview only
        ("body:numbers", REPORT, True),
        ("content:numbers", REPORT, True),
        ("contents:numbers", REPORT, True),
        ("body:report", REPORT, False),  # "report" is in the subject, not the preview
        # from: -> ORIG or SENDER, not TO
        ("from:alice", FROM_ALICE, True),
        ("from:alice", SENDER_ALICE, True),
        ("from:alice", TO_ALICE, False),
        # to: / cc:
        ("to:alice", TO_ALICE, True),
        ("to:alice", FROM_ALICE, False),
        ("cc:bob", CC_BOB, True),
        ("cc:bob", TO_ALICE, False),
        # participants: -> any recipient row
        ("participants:alice", TO_ALICE, True),
        ("participants:alice", FROM_ALICE, True),
        ("participants:bob", CC_BOB, True),
        # attachment: -> Attachment.name
        ("attachment:invoice", WITH_ATTACH, True),
        ("attachment:invoice", REPORT, False),
        # hasattachment(s): true/false, and a garbage value is UNKNOWN -> matches all
        ("hasattachment:true", WITH_ATTACH, True),
        ("hasattachment:true", NO_ATTACH, False),
        ("hasattachments:yes", WITH_ATTACH, True),
        ("hasattachment:false", NO_ATTACH, True),
        ("hasattachment:false", WITH_ATTACH, False),
        ("hasattachment:maybe", WITH_ATTACH, True),  # UNKNOWN -> superset match
        ("hasattachment:maybe", NO_ATTACH, True),
    ],
)
def test_honored_fields(query: str, item: Item, expected: bool) -> None:
    assert _matches(query, item) is expected


def test_phrase_preserves_spaces() -> None:
    two_word = _item(subject="Quarterly Report")
    assert _matches('subject:"Quarterly Report"', two_word) is True
    # A phrase is a contiguous substring, not two independent words.
    reordered = _item(subject="Report, Quarterly")
    assert _matches('subject:"Quarterly Report"', reordered) is False


def test_bare_phrase() -> None:
    item = _item(subject="the quick brown fox")
    assert _matches('"quick brown"', item) is True
    assert _matches('"brown quick"', item) is False


def test_smart_quotes_normalized() -> None:
    item = _item(subject="Quarterly Report")
    assert _matches("subject:“Quarterly Report”", item) is True


# --------------------------------------------------------------------------- #
# Boolean grammar, precedence, implicit AND, operator-casing.
# --------------------------------------------------------------------------- #


def test_implicit_and() -> None:
    both = _item(subject="Report", body_preview="the numbers")
    assert _matches("report numbers", both) is True
    assert _matches("report missing", both) is False


def test_explicit_and_or_not() -> None:
    report = _item(subject="Report")
    memo = _item(subject="Memo")
    assert _matches("report AND memo", report) is False
    assert _matches("report OR memo", report) is True
    assert _matches("report OR memo", memo) is True
    assert _matches("NOT report", memo) is True
    assert _matches("NOT report", report) is False


def test_precedence_not_over_and_over_or() -> None:
    # a OR b AND c  ==  a OR (b AND c)
    a_only = _item(subject="alpha")
    bc = _item(subject="beta gamma")
    b_only = _item(subject="beta")
    assert _matches("alpha OR beta AND gamma", a_only) is True
    assert _matches("alpha OR beta AND gamma", bc) is True
    assert _matches("alpha OR beta AND gamma", b_only) is False  # b without c fails the AND


def test_parentheses_override_precedence() -> None:
    # (a OR b) AND c
    ac = _item(subject="alpha gamma")
    a_only = _item(subject="alpha")
    assert _matches("(alpha OR beta) AND gamma", ac) is True
    assert _matches("(alpha OR beta) AND gamma", a_only) is False


def test_lowercase_and_is_a_bare_term() -> None:
    # lowercase "and" is not an operator: it is a substring search term.
    command = _item(subject="Command center")
    report = _item(subject="Report")
    assert _matches("and", command) is True
    assert _matches("and", report) is False


# --------------------------------------------------------------------------- #
# Kleene three-valued unknown-field rulings.
# --------------------------------------------------------------------------- #


def test_unknown_field_and_equivalence() -> None:
    # x AND unknown: == x
    has_x = _item(subject="alpha")
    no_x = _item(subject="beta")
    assert _matches("alpha AND isread:true", has_x) is True
    assert _matches("alpha AND isread:true", no_x) is False


def test_unknown_field_or_is_match_all() -> None:
    # x OR unknown: == match-all
    has_x = _item(subject="alpha")
    no_x = _item(subject="beta")
    assert _matches("alpha OR isread:true", has_x) is True
    assert _matches("alpha OR isread:true", no_x) is True


def test_not_unknown_is_match_all() -> None:
    assert _matches("NOT isread:true", _item(subject="anything")) is True


def test_all_unknown_is_match_all() -> None:
    assert _matches("isread:true size:big", _item(subject="anything")) is True


def test_not_of_and_with_unknown_is_match_all() -> None:
    # NOT (x AND unknown:) == match-all (the fixer's Kleene fix vs the draft).
    has_x = _item(subject="alpha")
    no_x = _item(subject="beta")
    assert _matches("NOT (alpha AND isread:true)", has_x) is True
    assert _matches("NOT (alpha AND isread:true)", no_x) is True


def test_not_of_or_with_unknown_excludes_the_known_term() -> None:
    # NOT (x OR unknown:) folds under strong Kleene to NOT x — a valid superset of
    # the client's local (NOT x AND NOT unknown) filter, so it never under-returns.
    # (The spec's item-1 test line calls this "match-all"; that is a slip — strong
    # Kleene, which the same spec mandates, excludes the x-matching items here.)
    has_x = _item(subject="alpha")
    no_x = _item(subject="beta")
    assert _matches("NOT (alpha OR isread:true)", has_x) is False
    assert _matches("NOT (alpha OR isread:true)", no_x) is True


def test_unknown_field_tokens_recorded() -> None:
    node = parse_query_string("alpha AND isread:true OR size:big")
    assert unknown_field_terms(node) == ["isread:true", "size:big"]
    assert unknown_field_terms(parse_query_string("subject:report")) == []


# --------------------------------------------------------------------------- #
# Never-error parse fallback.
# --------------------------------------------------------------------------- #


def test_fallback_preserves_fielded_semantics() -> None:
    # An unbalanced paren must NOT demote subject:report to a literal bare search.
    report_subject = _item(subject="Report")
    report_body = _item(body_preview="Report")
    assert _matches("subject:report (", report_subject) is True
    assert _matches("subject:report (", report_body) is False  # would be True if demoted to bare


def test_fallback_drops_dangling_operator() -> None:
    from_alice = _item(orig=(("Alice", "alice@example.com"),))
    to_alice = _item(to=(("Alice", "alice@example.com"),))
    assert _matches("from:alice AND", from_alice) is True
    assert _matches("from:alice AND", to_alice) is False


def test_fallback_no_usable_terms_is_match_all() -> None:
    assert _matches("((", _item(subject="anything")) is True
    assert _matches(") )", _item(subject="anything")) is True


def test_empty_and_whitespace_are_match_all() -> None:
    assert isinstance(parse_query_string(""), type(parse_query_string("   ")))
    assert _matches("", _item(subject="anything")) is True
    assert _matches("   ", _item(subject="anything")) is True
