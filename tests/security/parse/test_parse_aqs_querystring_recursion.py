"""ews.aqs.parse_query_string can raise RecursionError despite its "never raises"
contract.

Attacker: (3) another signed-in account, via an authenticated FindItem whose ``m:QueryString`` is
passed verbatim to ``parse_query_string`` (``ews/operations/finditem.py`` -- the only non-test
caller besides the already-safe inbox-rules path; see that file's predicate-lowering, which
quotes any value containing a paren and so never emits deep nesting).

``ews/aqs.py``'s ``_Parser._parse_unary`` recurses once per ``(`` and once per ``NOT`` with no
depth counter; ``parse_query_string``'s own docstring promises "never raises" and catches only
``_ParseError``, so a QueryString with enough nested parens (or enough leading ``NOT``) overflows
Python's recursion limit and lets ``RecursionError`` escape -- in ``finditem.py`` this is not
caught either, so it would reach the EWS transport as an unhandled exception (HTTP 500 on the
attacker's own request; confirmed by reading ``ews/transport.py``'s ``handle_post``, which catches
only ``AuthError``/``SoapParseError``/``OperationNotSupportedError``/``ImpersonationDeniedError``).

Secure behaviour asserted: ``parse_query_string`` must return a ``Node`` (its documented
contract), not raise, for a QueryString built to exceed the recursion limit. The query here
(2,000 nested parens, string length ~4 KB) finishes in well under a second either way -- this is
a correctness/recursion-depth bug, not a memory- or CPU-amplification one, so there is no sizing
concern against the probe caps.
"""

from __future__ import annotations

import inspect
import sys
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer

from pyexchangeserver.ews.aqs import (
    _MAX_NESTING_DEPTH,
    And,
    Node,
    Not,
    Or,
    Term,
    compile_predicate,
    parse_query_string,
    unknown_field_terms,
)
from pyexchangeserver.ews.client import EwsClient
from pyexchangeserver.ews.transport import build_ews_app
from pyexchangeserver.store import (
    Item,
    SpecialFolder,
    create_db_engine,
    create_item,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)
from pyexchangeserver.store.service import folder_by_role

#: Comfortably past CPython's default recursion limit (1000); each "(" costs one recursive call.
_DEPTH = 2_000


def test_parse_query_string_never_raises_on_deeply_nested_parens() -> None:
    query = "(" * _DEPTH + "a" + ")" * _DEPTH
    node = parse_query_string(query)
    assert isinstance(node, Node), (
        f"parse_query_string({_DEPTH} nested parens) should degrade to a match-all-safe Node per "
        f"its own 'never raises' contract, not propagate RecursionError out to the FindItem "
        f"handler (HTTP 500 on the caller's own authenticated request)"
    )


def test_parse_query_string_never_raises_on_many_leading_not() -> None:
    query = "NOT " * _DEPTH + "a"
    node = parse_query_string(query)
    assert isinstance(node, Node), (
        f"parse_query_string({_DEPTH} leading NOT) should degrade to a match-all-safe Node per "
        f"its own 'never raises' contract, not propagate RecursionError"
    )


def _nested_parens(depth: int) -> str:
    return "(" * depth + "a OR b" + ")" * depth


def test_an_ordinary_nested_query_keeps_its_structure() -> None:
    node = parse_query_string("NOT (from:a OR (to:b AND cc:c)) subject:d")
    assert isinstance(node, And)
    negated, last = node.children
    assert isinstance(negated, Not) and isinstance(negated.child, Or)
    assert isinstance(negated.child.children[1], And) and isinstance(last, Term)


def test_nesting_up_to_the_limit_is_kept_as_structure_and_past_it_is_not() -> None:
    """Past the limit the query degrades the way a malformed one does: its terms, ANDed."""
    assert isinstance(parse_query_string("NOT " * _MAX_NESTING_DEPTH + "a"), Not)
    assert isinstance(parse_query_string("NOT " * (_MAX_NESTING_DEPTH + 1) + "a"), Term)
    assert isinstance(parse_query_string(_nested_parens(_MAX_NESTING_DEPTH)), Or)
    assert isinstance(parse_query_string(_nested_parens(_MAX_NESTING_DEPTH + 1)), And)


def test_the_deepest_tree_the_limit_allows_can_be_walked_and_evaluated() -> None:
    """The tree is walked too: ``unknown_field_terms`` and ``evaluate`` recurse once per level."""
    query = "x:1"
    for _ in range(_MAX_NESTING_DEPTH):
        query = f"(x:1 OR x:2 AND {query})"  # two levels of tree for each bracket
    node = parse_query_string(query)
    assert isinstance(node, Or)
    assert len(unknown_field_terms(node)) == 2 * _MAX_NESTING_DEPTH + 1
    assert compile_predicate(node)(Item())  # unknown terms match: a superset is what is asked


def test_parse_query_string_falls_back_when_the_caller_has_little_stack_left() -> None:
    """The limit keeps the parse small, not the stack it is called on."""
    query = _nested_parens(_MAX_NESTING_DEPTH // 2)  # within the limit, but needs ~60 frames
    limit = sys.getrecursionlimit()
    sys.setrecursionlimit(len(inspect.stack(0)) + 40)
    try:
        node = parse_query_string(query)
    finally:
        sys.setrecursionlimit(limit)
    assert isinstance(node, And)  # the terms ANDed, not the Or the structure would give


@pytest_asyncio.fixture
async def alice(tmp_path: Path) -> AsyncIterator[EwsClient]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'ews.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        user = create_user(session, "alice@example.com", "pw")
        session.flush()
        assert user.mailbox is not None
        inbox = folder_by_role(session, user.mailbox.id, SpecialFolder.INBOX)
        assert inbox is not None
        create_item(
            session,
            folder=inbox,
            message_class="IPM.Note",
            subject="a note",
            date_received=datetime(2026, 1, 1, tzinfo=UTC),
        )
    client = TestClient(TestServer(build_ews_app(factory)))
    await client.start_server()
    try:
        yield EwsClient(client, username="alice@example.com", password="pw")
    finally:
        await client.close()
        engine.dispose()


@pytest.mark.parametrize(
    "query",
    [
        pytest.param("subject:note", id="ordinary-control"),
        pytest.param("(" * _DEPTH + "note" + ")" * _DEPTH, id="nested-parens"),
        pytest.param("NOT " * _DEPTH + "note", id="leading-nots"),
    ],
)
async def test_find_item_answers_a_deeply_nested_query_string(alice: EwsClient, query: str) -> None:
    """The caller gets an ordinary FindItem answer, not the HTTP 500 of a RecursionError."""
    (message,) = await alice.find_item("inbox", query_string=query)
    assert message.get("ResponseClass") == "Success"
