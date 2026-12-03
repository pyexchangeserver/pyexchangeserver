"""AQS/KQL QueryString parsing for FindItem server-side search.

A pure module — no imports from :mod:`.operations` — turning an m:QueryString
string into a predicate over stored :class:`~pyexchangeserver.store.models.Item`
rows. The grammar is the documented Advanced Query Syntax subset (the shape
Outlook for Mac and macOS Mail emit for "search on server"), matched with the
exact casefolded-substring semantics of :func:`store.search._matches` — never
tokenized or stemmed.

Two entry points:

``parse_query_string(text) -> Node``
    Tokenize + recursive-descent parse into a boolean tree. Never raises: a
    malformed query degrades to a match-all-safe tree (see below), so the caller
    can always compile a predicate.

``compile_predicate(node) -> Callable[[Item], bool]``
    Fold the tree into a per-item test.

**Superset principle.** Server-side search may return MORE than the client
asked, never less — clients re-filter locally. Unrecognized ``field:`` terms
(``isread:``, ``size:``, date words, …) therefore evaluate to a third truth
value UNKNOWN, and the tree is folded with strong Kleene three-valued logic; an
item matches iff the root is True OR UNKNOWN. That reproduces every intuitive
ruling (``x AND unknown:`` ≡ ``x``; ``x OR unknown:``, ``NOT unknown:``, an
all-unknown query ≡ match-all) while never under-returning inside a negated AND.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field

from ..store import Item, RecipientType

# Kleene truth value: True / False / None (= UNKNOWN).
Truth = bool | None


def _kleene_not(value: Truth) -> Truth:
    """``NOT U = U``; otherwise ordinary negation."""
    return None if value is None else not value


def _kleene_and(values: Iterable[Truth]) -> Truth:
    """``F`` if any operand is False, else ``U`` if any is UNKNOWN, else ``T``."""
    seen_unknown = False
    for value in values:
        if value is False:
            return False
        if value is None:
            seen_unknown = True
    return None if seen_unknown else True


def _kleene_or(values: Iterable[Truth]) -> Truth:
    """``T`` if any operand is True, else ``U`` if any is UNKNOWN, else ``F``."""
    seen_unknown = False
    for value in values:
        if value is True:
            return True
        if value is None:
            seen_unknown = True
    return None if seen_unknown else False


# --------------------------------------------------------------------------- #
# Per-field match helpers — all casefolded substring, `_matches`' semantics.
# --------------------------------------------------------------------------- #

_FROM_TYPES = frozenset({RecipientType.ORIG, RecipientType.SENDER})
_TO_TYPES = frozenset({RecipientType.TO})
_CC_TYPES = frozenset({RecipientType.CC})

_TRUE_WORDS = frozenset({"true", "yes", "1"})
_FALSE_WORDS = frozenset({"false", "no", "0"})


def _contains(value: str, texts: Iterable[str]) -> bool:
    folded = value.casefold()
    return any(folded in text.casefold() for text in texts)


def _bare_haystacks(item: Item) -> list[str]:
    """Today's free-text haystacks: subject + body preview + all participants."""
    texts = [item.subject or "", item.body_preview or ""]
    for recipient in item.recipients:
        texts.append(recipient.display_name or "")
        texts.append(recipient.email_address or "")
    return texts


def _recipient_texts(item: Item, types: frozenset[RecipientType] | None) -> list[str]:
    """Name + address of every recipient row (optionally of the given types)."""
    texts: list[str] = []
    for recipient in item.recipients:
        if types is None or recipient.recipient_type in types:
            texts.append(recipient.display_name or "")
            texts.append(recipient.email_address or "")
    return texts


def _attachment_names(item: Item) -> list[str]:
    return [attachment.name or "" for attachment in item.attachments]


# --------------------------------------------------------------------------- #
# Nodes
# --------------------------------------------------------------------------- #


class Node:
    """A parsed QueryString subtree; ``evaluate`` yields a Kleene truth value."""

    __slots__ = ()

    def evaluate(self, item: Item) -> Truth:  # pragma: no cover - abstract
        raise NotImplementedError


@dataclass(slots=True)
class MatchAll(Node):
    """Empty or fully-degraded query: matches every item."""

    def evaluate(self, item: Item) -> Truth:
        return True


@dataclass(slots=True)
class Term(Node):
    """One leaf term.

    ``matcher`` returns the Kleene value for this item; ``raw`` is the original
    ``field:value`` text, kept for the unknown-field WARNING log and
    empty for recognized terms.
    """

    matcher: Callable[[Item], Truth]
    raw: str = ""

    def evaluate(self, item: Item) -> Truth:
        return self.matcher(item)


@dataclass(slots=True)
class Not(Node):
    child: Node

    def evaluate(self, item: Item) -> Truth:
        return _kleene_not(self.child.evaluate(item))


@dataclass(slots=True)
class And(Node):
    children: list[Node] = field(default_factory=list)

    def evaluate(self, item: Item) -> Truth:
        return _kleene_and(child.evaluate(item) for child in self.children)


@dataclass(slots=True)
class Or(Node):
    children: list[Node] = field(default_factory=list)

    def evaluate(self, item: Item) -> Truth:
        return _kleene_or(child.evaluate(item) for child in self.children)


def compile_predicate(node: Node) -> Callable[[Item], bool]:
    """A per-item test: an item matches iff the tree is True OR UNKNOWN."""
    return lambda item: node.evaluate(item) is not False


def unknown_field_terms(node: Node) -> list[str]:
    """Every unrecognized ``field:value`` token in the tree, in reading order.

    The item-4e WARNING logs these once per request; they are also the session-2
    evidence for which fields real clients send that we do not yet honor.
    """
    found: list[str] = []

    def walk(current: Node) -> None:
        if isinstance(current, Term):
            if current.raw:
                found.append(current.raw)
        elif isinstance(current, Not):
            walk(current.child)
        elif isinstance(current, (And, Or)):
            for child in current.children:
                walk(child)

    walk(node)
    return found


# --------------------------------------------------------------------------- #
# Term construction
# --------------------------------------------------------------------------- #


def _hasattachment_matcher(value: str) -> Callable[[Item], Truth]:
    folded = value.casefold()
    if folded in _TRUE_WORDS:
        return lambda item: bool(item.attachments)
    if folded in _FALSE_WORDS:
        return lambda item: not item.attachments
    return lambda item: None  # any other value is UNKNOWN (1d)


def _term_node(field_name: str | None, value: str) -> Node:
    """Build a :class:`Term` (or :class:`MatchAll`) for one tokenized term.

    ``field_name`` is None for a bare word/phrase (already lowercased when set).
    An unrecognized field yields an UNKNOWN term that also carries its raw text
    for logging.
    """
    if field_name is None:
        return Term(lambda item: _contains(value, _bare_haystacks(item)))
    if field_name == "subject":
        return Term(lambda item: _contains(value, [item.subject or ""]))
    if field_name in ("body", "content", "contents"):
        return Term(lambda item: _contains(value, [item.body_preview or ""]))
    if field_name == "from":
        return Term(lambda item: _contains(value, _recipient_texts(item, _FROM_TYPES)))
    if field_name == "to":
        return Term(lambda item: _contains(value, _recipient_texts(item, _TO_TYPES)))
    if field_name == "cc":
        return Term(lambda item: _contains(value, _recipient_texts(item, _CC_TYPES)))
    if field_name == "participants":
        return Term(lambda item: _contains(value, _recipient_texts(item, None)))
    if field_name == "attachment":
        return Term(lambda item: _contains(value, _attachment_names(item)))
    if field_name in ("hasattachment", "hasattachments"):
        return Term(_hasattachment_matcher(value))
    return Term(lambda item: None, raw=f"{field_name}:{value}")  # unknown field -> UNKNOWN (1d)


# --------------------------------------------------------------------------- #
# Tokenizer
# --------------------------------------------------------------------------- #


@dataclass(slots=True, frozen=True)
class _TermTok:
    """A word/phrase/``field:value`` token; ``field`` is None for a bare term."""

    field: str | None
    value: str
    quoted: bool


_LPAREN = "("
_RPAREN = ")"
_OPERATORS = frozenset({"AND", "OR", "NOT"})

_Token = _TermTok | str  # str is only "(" or ")"


def _is_op(token: _Token | None, name: str) -> bool:
    """A standalone uppercase operator token — a bare/quoted word never is."""
    return (
        isinstance(token, _TermTok)
        and token.field is None
        and not token.quoted
        and token.value == name
    )


def _is_any_op(token: _Token) -> bool:
    """A standalone uppercase AND/OR/NOT token (a structural token in fallback)."""
    return (
        isinstance(token, _TermTok)
        and token.field is None
        and not token.quoted
        and token.value in _OPERATORS
    )


def _tokenize(text: str) -> list[_Token]:
    """Split into term and paren tokens.

    Curly quotes (macOS autocorrect) are normalized first. A ``field:`` prefix is
    a leading run of letters immediately followed by a colon; the value that
    follows may be a double-quoted phrase (spaces preserved) or a bare word.
    Parens outside quotes are structural.
    """
    source = text.replace("“", '"').replace("”", '"')
    tokens: list[_Token] = []
    i, n = 0, len(source)
    while i < n:
        char = source[i]
        if char.isspace():
            i += 1
            continue
        if char in "()":
            tokens.append(char)
            i += 1
            continue
        # Optional field prefix: letters then ':'.
        field_name: str | None = None
        start = i
        while i < n and source[i].isalpha():
            i += 1
        if i > start and i < n and source[i] == ":":
            field_name = source[start:i].lower()
            i += 1  # past the colon
        else:
            i = start  # no prefix; re-read from the start as a value
        # Value: a quoted phrase or a bare run.
        if i < n and source[i] == '"':
            i += 1
            value_start = i
            while i < n and source[i] != '"':
                i += 1
            value = source[value_start:i]
            if i < n:
                i += 1  # closing quote
            tokens.append(_TermTok(field_name, value, quoted=True))
        else:
            value_start = i
            while i < n and not source[i].isspace() and source[i] not in '()"':
                i += 1
            tokens.append(_TermTok(field_name, source[value_start:i], quoted=False))
    return tokens


# --------------------------------------------------------------------------- #
# Recursive-descent parser (precedence NOT > AND > OR)
# --------------------------------------------------------------------------- #

#: Deepest nesting of brackets and NOTs read as structure (a person stops at a handful).
_MAX_NESTING_DEPTH = 32


class _ParseError(Exception):
    """A structural failure; the caller falls back to bag-of-terms."""


class _Parser:
    def __init__(self, tokens: Sequence[_Token]) -> None:
        self._tokens = tokens
        self._pos = 0
        self._depth = 0  # brackets and NOTs open at this point

    def _peek(self) -> _Token | None:
        return self._tokens[self._pos] if self._pos < len(self._tokens) else None

    def _nested(self, parse: Callable[[], Node]) -> Node:
        """``parse()`` one level of brackets / NOT deeper.

        The parse and every later walk over the tree (``evaluate``, ``unknown_field_terms``)
        recurse once per level, so a query nested past :data:`_MAX_NESTING_DEPTH` is refused here
        (the caller falls back to bag-of-terms) instead of overflowing Python's stack.
        """
        if self._depth >= _MAX_NESTING_DEPTH:
            raise _ParseError("nested too deeply")
        self._depth += 1
        node = parse()
        self._depth -= 1
        return node

    def parse(self) -> Node:
        node = self._parse_or()
        if self._pos != len(self._tokens):
            raise _ParseError("trailing tokens")
        return node

    def _parse_or(self) -> Node:
        children = [self._parse_and()]
        while _is_op(self._peek(), "OR"):
            self._pos += 1
            children.append(self._parse_and())
        return Or(children) if len(children) > 1 else children[0]

    def _parse_and(self) -> Node:
        children = [self._parse_unary()]
        while True:
            token = self._peek()
            if token is None or token == _RPAREN or _is_op(token, "OR"):
                break
            if _is_op(token, "AND"):
                self._pos += 1  # explicit AND
            # NOT, "(", or a term here is an implicit-AND continuation.
            children.append(self._parse_unary())
        return And(children) if len(children) > 1 else children[0]

    def _parse_unary(self) -> Node:
        token = self._peek()
        if _is_op(token, "NOT"):
            self._pos += 1
            return Not(self._nested(self._parse_unary))
        if token == _LPAREN:
            self._pos += 1
            node = self._nested(self._parse_or)
            if self._peek() != _RPAREN:
                raise _ParseError("unbalanced parens")
            self._pos += 1
            return node
        if isinstance(token, _TermTok) and not _is_op(token, "AND") and not _is_op(token, "OR"):
            self._pos += 1
            return _term_node(token.field, token.value)
        raise _ParseError("expected a term")


def _fallback(tokens: Sequence[_Token]) -> Node:
    """Discard structural tokens; AND every surviving term.

    Parens and standalone operator tokens are dropped; every remaining term
    keeps its full fielded semantics. Nothing usable → match-all.
    """
    terms = [
        _term_node(token.field, token.value)
        for token in tokens
        if isinstance(token, _TermTok) and not _is_any_op(token)
    ]
    if not terms:
        return MatchAll()
    return And(terms) if len(terms) > 1 else terms[0]


def parse_query_string(text: str) -> Node:
    """Parse an m:QueryString into a boolean tree; never raises.

    Empty/whitespace input and any unparseable structure (unbalanced parens,
    dangling operator, brackets or NOTs nested past :data:`_MAX_NESTING_DEPTH`)
    degrade to a match-all-safe tree — the former to :class:`MatchAll`, the
    latter to the surviving terms under implicit AND.
    """
    tokens = _tokenize(text)
    if not tokens:
        return MatchAll()
    try:
        return _Parser(tokens).parse()
    except (_ParseError, RecursionError):  # RecursionError: the caller's stack is already deep
        return _fallback(tokens)
